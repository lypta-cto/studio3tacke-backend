"""Sales — gift vouchers, sales points, the product catalogue and sales."""

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models.sales import SaleKind, SalesPointKind, VoucherStatus
from app.models.studio import Channel, ProgramKind
from app.schemas.common import Currency, Money, PositiveMoney
from app.schemas.studio import ClientRef, EntryBrief, PaymentIn, PaymentState


def _blank_is_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


# --- Vouchers -----------------------------------------------------------------


class VoucherCreate(BaseModel):
    """Sold: the buyer (`buyer` — a client id or a new name), who it is for (a
    client, or just a name), what for (a kind of program, or one program),
    the value (the program's price unless given), the channel (the buyer's
    unless given), the day (today), and the payment — `payment: {}` takes the
    whole value into the cash jar today. A code is made unless given."""

    buyer: ClientRef
    recipient_id: uuid.UUID | None = None
    recipient_name: str | None = Field(default=None, max_length=160)
    program_kind: ProgramKind | None = None  # default: workshop
    program_id: uuid.UUID | None = None
    value: PositiveMoney | None = None
    currency: Currency | None = None
    channel: Channel | None = None
    sold_on: dt.date | None = None
    valid_until: dt.date | None = None
    code: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=2000)
    payment: PaymentIn | None = None

    @field_validator("recipient_name", "code", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class VoucherUpdate(BaseModel):
    """Who it is for, how long it is valid, the note; `status: expired` (or
    back to `sold`). Redeeming has its own endpoint."""

    recipient_id: uuid.UUID | None = None
    recipient_name: str | None = Field(default=None, max_length=160)
    program_kind: ProgramKind | None = None
    program_id: uuid.UUID | None = None
    value: PositiveMoney | None = None
    channel: Channel | None = None
    valid_until: dt.date | None = None
    code: str | None = Field(default=None, max_length=40)
    status: VoucherStatus | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("recipient_name", "code", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class VoucherRedeem(BaseModel):
    """Used on a booking (a seat) or a course block — exactly one."""

    booking_id: uuid.UUID | None = None
    enrollment_id: uuid.UUID | None = None
    date: dt.date | None = None


class VoucherRead(BaseModel):
    id: uuid.UUID
    code: str
    buyer_id: uuid.UUID
    buyer_name: str
    recipient_id: uuid.UUID | None
    recipient_name: str | None  # the profile's name when there is one
    program_kind: ProgramKind | None
    program_id: uuid.UUID | None
    program_name: str | None
    value: float
    currency: str
    channel: Channel | None
    sold_on: dt.date
    valid_until: dt.date | None
    status: VoucherStatus
    redeemed_on: dt.date | None
    redeemed_booking_id: uuid.UUID | None
    redeemed_enrollment_id: uuid.UUID | None
    # Where it was used: "Wheel throwing · Sat 9 Nov 11:00"
    redeemed_for: str | None
    payment: PaymentState
    payments: list[EntryBrief] = []
    note: str | None
    created_at: dt.datetime


class VoucherResult(BaseModel):
    voucher: VoucherRead
    warning: str | None = None
    entry: EntryBrief | None = None


# --- Sales points and products ---------------------------------------------------


class SalesPointFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    kind: SalesPointKind | None = None
    note: str | None = Field(default=None, max_length=2000)
    archived: bool | None = None
    sort_order: int | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class SalesPointCreate(SalesPointFields):
    name: str = Field(min_length=1, max_length=120)


class SalesPointUpdate(SalesPointFields):
    """A PATCH changes only what it names."""


class SalesPointRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: SalesPointKind
    note: str | None
    archived: bool
    sort_order: int


class ProductFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    price: Money | None = None
    currency: Currency | None = None
    archived: bool | None = None
    sort_order: int | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class ProductCreate(ProductFields):
    name: str = Field(min_length=1, max_length=160)


class ProductUpdate(ProductFields):
    """A PATCH changes only what it names."""


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    price: Decimal | None
    currency: str
    archived: bool
    sort_order: int

    @field_serializer("price")
    def _number(self, value: Decimal | None) -> float | None:
        return None if value is None else float(value)


# --- Sales --------------------------------------------------------------------------


class SaleCreate(BaseModel):
    """A product (from the catalogue, or free text in `description`) sold at
    a sales point (the studio unless named), or a service (a program of kind
    `service`, e.g. kiln firing). The unit price is the product's or the
    program's unless given. `payment: {}` takes the whole total into the
    cash jar today."""

    kind: SaleKind = SaleKind.PRODUCT
    product_id: uuid.UUID | None = None
    program_id: uuid.UUID | None = None
    description: str | None = Field(default=None, max_length=255)
    quantity: int = Field(default=1, ge=1, le=10000)
    unit_price: Money | None = None
    currency: Currency | None = None
    date: dt.date | None = None
    client: ClientRef | None = None
    sales_point_id: uuid.UUID | None = None
    note: str | None = Field(default=None, max_length=2000)
    payment: PaymentIn | None = None

    @field_validator("description", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class SaleUpdate(BaseModel):
    description: str | None = Field(default=None, max_length=255)
    quantity: int | None = Field(default=None, ge=1, le=10000)
    unit_price: Money | None = None
    date: dt.date | None = None
    client_id: uuid.UUID | None = None
    sales_point_id: uuid.UUID | None = None
    note: str | None = Field(default=None, max_length=2000)


class SaleRead(BaseModel):
    id: uuid.UUID
    date: dt.date
    kind: SaleKind
    product_id: uuid.UUID | None
    program_id: uuid.UUID | None
    description: str
    quantity: int
    unit_price: float
    total: float
    currency: str
    client_id: uuid.UUID | None
    client_name: str | None
    sales_point_id: uuid.UUID | None
    sales_point_name: str | None
    payment: PaymentState
    payments: list[EntryBrief] = []
    note: str | None
    created_at: dt.datetime


class SaleResult(BaseModel):
    sale: SaleRead
    warning: str | None = None
    entry: EntryBrief | None = None
