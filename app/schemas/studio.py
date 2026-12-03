"""Studio — programs, sessions, clients, group bookings, course blocks, events.

Times on the wire are ISO with Belgrade's offset ("2026-12-10T18:00:00+01:00"):
the API turns every stored time into the studio's own before it leaves, so the
page can show the wall-clock time as written. A time sent without an offset is
read as Belgrade's.

Money is a float on the wire; `Money` fields take up to two decimals.
"""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models.money import EntryKind
from app.models.studio import (
    BookingStatus,
    Channel,
    ClientKind,
    EnrollmentStatus,
    EventType,
    ProgramKind,
    SessionStatus,
)
from app.schemas.common import Currency, Money, PositiveMoney
from app.schemas.team import TeamBrief


def _blank_is_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def Percent():  # noqa: N802 — reads like a type in the field lists
    return Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)


class CurrencyAmount(BaseModel):
    currency: str
    amount: float


# --- Money hanging off studio things -----------------------------------------


class PaymentIn(BaseModel):
    """A payment written with the thing it pays for. Everything is optional:
    the amount is what is still due, the account the cash jar, the date
    today, the category the one that fits (Workshop, Course, Voucher…)."""

    amount: PositiveMoney | None = None
    account_id: uuid.UUID | None = None
    date: dt.date | None = None
    category_id: uuid.UUID | None = None
    note: str | None = Field(default=None, max_length=2000)
    # Default: when the payer is a company
    needs_invoice: bool | None = None

    @field_validator("note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class RefundIn(BaseModel):
    """Money given back: the amount, from the cash jar unless another account
    is named, today unless another day is."""

    amount: PositiveMoney
    account_id: uuid.UUID | None = None
    date: dt.date | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class EntryBrief(BaseModel):
    """A Money line as a studio thing lists it."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    date: dt.date
    kind: EntryKind
    amount: Decimal
    currency: str
    account_id: uuid.UUID
    category_id: uuid.UUID | None
    note: str | None

    @field_serializer("amount")
    def _number(self, value: Decimal) -> float:
        return float(value)


PaymentStatus = Literal["unpaid", "partly_paid", "paid", "no_price"]


class PaymentState(BaseModel):
    """What is owed and what came in. `paid` is net of refunds; `vouchers` is
    what redeemed vouchers cover (no new money); `due` = total − paid −
    vouchers (below zero: overpaid; 0 when marked paid; null with no price).
    `no_price`: nothing agreed yet, whatever came in. A class of a course
    block carries its block's state."""

    total: float | None
    paid: float
    refunded: float
    vouchers: float
    due: float | None
    status: PaymentStatus


class VoucherBrief(BaseModel):
    id: uuid.UUID
    code: str
    value: float
    currency: str


# --- Clients (people and companies) ---------------------------------------------


class ClientFields(BaseModel):
    kind: ClientKind | None = None
    name: str | None = Field(default=None, min_length=1, max_length=160)
    phone: str | None = Field(default=None, max_length=60)
    email: str | None = Field(default=None, max_length=255)
    instagram: str | None = Field(default=None, max_length=120)
    tax_id: str | None = Field(default=None, max_length=20)
    birthday: dt.date | None = None
    notes: str | None = Field(default=None, max_length=8000)
    tags: list[str] | None = None
    channel: Channel | None = None
    source: str | None = Field(default=None, max_length=120)
    archived: bool | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("phone", "email", "notes", "source", "tax_id")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)

    @field_validator("instagram")
    @classmethod
    def _handle(cls, value: str | None) -> str | None:
        return instagram_handle(value)

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str] | None) -> list[str] | None:
        """Trimmed, lower case, each once, in the order given."""
        if value is None:
            return None
        seen: list[str] = []
        for tag in value:
            tag = tag.strip().lower()[:40]
            if tag and tag not in seen:
                seen.append(tag)
        return seen


def instagram_handle(value: str | None) -> str | None:
    """ "@lara.k", "lara.k" and "https://instagram.com/lara.k/" are one handle."""
    value = _blank_is_none(value)
    if value is None:
        return None
    value = value.rstrip("/").rsplit("/", 1)[-1] if "instagram.com" in value else value
    return value.lstrip("@") or None


class ClientCreate(ClientFields):
    name: str = Field(min_length=1, max_length=160)


class ClientUpdate(ClientFields):
    """A PATCH changes only what it names."""


class ClientRef(BaseModel):
    """Someone already in the book (`client_id`), or someone new: a profile is
    made from the name (and whatever else is given). The API never matches
    names by itself — two Anas are two people."""

    client_id: uuid.UUID | None = None
    name: str | None = Field(default=None, max_length=160)
    phone: str | None = Field(default=None, max_length=60)
    email: str | None = Field(default=None, max_length=255)
    instagram: str | None = Field(default=None, max_length=120)
    kind: ClientKind | None = None
    channel: Channel | None = None

    @field_validator("name", "phone", "email")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)

    @field_validator("instagram")
    @classmethod
    def _handle(cls, value: str | None) -> str | None:
        return instagram_handle(value)


class ClientBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: ClientKind


class ClientStats(BaseModel):
    """Worked out from bookings, payments and vouchers on every read."""

    visits: int = 0  # came (as the payer or named on a booking)
    bookings: int = 0  # not cancelled
    no_shows: int = 0
    cancelled: int = 0
    moved: int = 0  # times a booking of theirs moved to another session
    upcoming: int = 0  # booked on a planned session still ahead
    first_visit: dt.datetime | None = None
    last_visit: dt.datetime | None = None
    next_session: dt.datetime | None = None
    programs: list[str] = []
    # Money lines with them as the client, net of refunds
    paid: list[CurrencyAmount] = []
    vouchers_bought: int = 0
    vouchers_received: int = 0
    course_blocks: int = 0
    regular: bool = False


class ClientRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: ClientKind
    name: str
    phone: str | None
    email: str | None
    instagram: str | None
    tax_id: str | None
    birthday: dt.date | None
    notes: str | None
    tags: list[str]
    channel: Channel | None
    source: str | None
    archived: bool
    created_at: dt.datetime
    stats: ClientStats = ClientStats()


class Visit(BaseModel):
    """One booking in a client's history: as the payer, or named on it."""

    booking_id: uuid.UUID
    session_id: uuid.UUID
    starts_at: dt.datetime | None  # null: date to be set
    program_id: uuid.UUID
    program_name: str
    program_kind: ProgramKind
    program_color: str | None
    title: str | None
    session_status: SessionStatus
    role: Literal["payer", "attendee"]
    # Their own status on it (an attendee may differ from the group)
    status: BookingStatus
    seats: int
    total: float | None
    currency: str
    payment_status: PaymentStatus
    moved: int
    enrollment_id: uuid.UUID | None


class ClientVoucher(BaseModel):
    id: uuid.UUID
    code: str
    role: Literal["bought", "received"]
    value: float
    currency: str
    status: str
    sold_on: dt.date
    # The recipient of one bought, the buyer of one received
    other_name: str | None


class ClientDetail(ClientRead):
    history: list[Visit] = []
    payments: list[EntryBrief] = []
    vouchers: list[ClientVoucher] = []


# --- Programs ---------------------------------------------------------------


class ProgramFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    kind: ProgramKind | None = None
    event_type: EventType | None = None
    price: Money | None = None
    child_price: Money | None = None
    currency: Currency | None = None
    classes_per_block: int | None = Field(default=None, ge=1, le=52)
    capacity: int | None = Field(default=None, ge=1, le=500)
    duration_minutes: int | None = Field(default=None, ge=5, le=24 * 60)
    description: str | None = Field(default=None, max_length=4000)
    color: str | None = Field(default=None, max_length=30)
    archived: bool | None = None
    sort_order: int | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("description", "color")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class ProgramCreate(ProgramFields):
    """A course without `classes_per_block` sells blocks of 4; an event
    without `event_type` is `other`."""

    name: str = Field(min_length=1, max_length=120)
    kind: ProgramKind


class ProgramUpdate(ProgramFields):
    """A PATCH changes only what it names."""


def _float(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


class ProgramRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: ProgramKind
    event_type: EventType | None
    price: Decimal | None
    child_price: Decimal | None
    currency: str
    classes_per_block: int | None
    capacity: int | None
    duration_minutes: int
    description: str | None
    color: str | None
    archived: bool
    sort_order: int
    # Filled by the list: how much it is used
    session_count: int = 0
    upcoming_count: int = 0
    last_session: dt.datetime | None = None

    @field_serializer("price", "child_price")
    def _number(self, value: Decimal | None) -> float | None:
        return _float(value)


class ProgramBrief(BaseModel):
    """What a session row needs of its program."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: ProgramKind
    event_type: EventType | None
    color: str | None
    price: Decimal | None
    child_price: Decimal | None
    currency: str

    @field_serializer("price", "child_price")
    def _number(self, value: Decimal | None) -> float | None:
        return _float(value)


# --- Sessions ---------------------------------------------------------------


class SessionFields(BaseModel):
    program_id: uuid.UUID | None = None
    title: str | None = Field(default=None, max_length=160)
    starts_at: dt.datetime | None = None
    ends_at: dt.datetime | None = None
    capacity: int | None = Field(default=None, ge=1, le=500)
    led_by: str | None = Field(default=None, max_length=120)
    # Who ran it: team member ids (a PATCH replaces the list)
    team_ids: list[uuid.UUID] | None = None
    note: str | None = Field(default=None, max_length=4000)
    status: SessionStatus | None = None
    # A dated session: its end becomes start + this. One whose date is to
    # be set: the length it will have
    duration_minutes: int | None = Field(default=None, ge=5, le=24 * 60)

    @field_validator("title", "led_by", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class SessionCreate(SessionFields):
    """A missing end is the start plus `duration_minutes`, or the program's
    length. No `starts_at`: the date is to be set (not for a course)."""

    program_id: uuid.UUID
    duration_minutes: int | None = Field(default=None, ge=5, le=24 * 60)


class SessionUpdate(SessionFields):
    """A PATCH changes only what it names. Moving the start without an end
    moves the end with it, keeping the length. Moving a session with people
    on it keeps where it was first planned (`rescheduled_from`). Setting the
    date of one still to schedule is the same edit; `starts_at: null` puts
    it back to "date to be set". `status: cancelled` cancels its bookings."""


class SeriesCreate(BaseModel):
    """A course's schedule at once: `count` sessions from the first one,
    every `every_weeks` weeks on the given weekdays (0 = Monday … 6 =
    Sunday; the first session's weekday when left out), each at the first
    one's time of day."""

    program_id: uuid.UUID
    starts_at: dt.datetime
    count: int = Field(ge=1, le=104)
    weekdays: list[int] | None = None
    every_weeks: int = Field(default=1, ge=1, le=8)
    duration_minutes: int | None = Field(default=None, ge=5, le=24 * 60)
    capacity: int | None = Field(default=None, ge=1, le=500)
    led_by: str | None = Field(default=None, max_length=120)
    team_ids: list[uuid.UUID] | None = None
    note: str | None = Field(default=None, max_length=4000)
    title: str | None = Field(default=None, max_length=160)

    @field_validator("weekdays")
    @classmethod
    def _weekdays(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        if not value or any(day < 0 or day > 6 for day in value):
            raise ValueError("Weekdays are 0 (Monday) to 6 (Sunday)")
        return sorted(set(value))

    @field_validator("title", "led_by", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class SessionRead(BaseModel):
    id: uuid.UUID
    program_id: uuid.UUID
    program: ProgramBrief
    title: str | None
    # Null: the date is to be set ("to schedule")
    starts_at: dt.datetime | None
    ends_at: dt.datetime | None
    # End − start; while the date is to be set, the length planned (or the
    # program's)
    duration_minutes: int | None = None
    # Where it was first planned, when it was moved with people on it
    rescheduled_from: dt.datetime | None
    # As set on the session (null: the program's) and as it applies
    capacity: int | None
    effective_capacity: int | None
    led_by: str | None
    team: list[TeamBrief] = []
    note: str | None
    status: SessionStatus
    # People: the seats of every booking that is not cancelled
    taken: int = 0
    attended: int = 0
    no_show: int = 0
    booking_count: int = 0  # group orders, not cancelled
    paid: int = 0  # bookings settled
    # Bookings that came but are not settled
    unpaid: int = 0


class SessionMoney(BaseModel):
    """What a session earned: its bookings' payments (net of refunds) less
    the expenses spent on it. Per currency."""

    currency: str
    income: float
    costs: float
    result: float


class Overview(BaseModel):
    """The agenda's range: its sessions and what they add up to."""

    start: dt.date
    end: dt.date
    sessions: list[SessionRead]
    session_count: int
    taken: int
    capacity: int
    unpaid: int
    # Sessions whose date is still to be set (not cancelled), oldest first
    to_schedule: list[SessionRead] = []


# --- Bookings ---------------------------------------------------------------


class AttendeeIn(ClientRef):
    """Someone named on a group booking besides the payer."""

    child: bool = False
    status: BookingStatus | None = None


class AttendeeUpdate(BaseModel):
    child: bool | None = None
    # Null: the booking's
    status: BookingStatus | None = None


class AttendeeRead(BaseModel):
    id: uuid.UUID
    client_id: uuid.UUID
    name: str
    child: bool
    status: BookingStatus | None
    # Their own status, or the booking's
    effective_status: BookingStatus


class MoveRead(BaseModel):
    id: uuid.UUID
    from_session_id: uuid.UUID | None
    to_session_id: uuid.UUID | None
    from_starts_at: dt.datetime
    to_starts_at: dt.datetime
    moved_at: dt.datetime
    note: str | None


class BookingCreate(ClientRef):
    """A group order: the payer (`client_id`, or someone new by `name`), the
    seats, the price per seat (the program's unless given), a discount (an
    amount or a percent — or a `total`, and the discount is what it takes to
    get there), the others by name if she has them, a payment taken at once,
    vouchers redeemed on it.

    For a lump sum (an event at one price) leave the seat prices out — of the
    request and of the program — and give `total`."""

    payer_attends: bool | None = None  # default: yes, unless there are no adult seats
    adults: int | None = Field(default=None, ge=0, le=500)  # default 1
    children: int = Field(default=0, ge=0, le=500)
    adult_price: Money | None = None
    child_price: Money | None = None
    currency: Currency | None = None
    discount_amount: Money | None = None
    discount_percent: Decimal | None = Percent()
    total: Money | None = None
    status: BookingStatus = BookingStatus.BOOKED
    attendees: list[AttendeeIn] = []
    note: str | None = Field(default=None, max_length=2000)
    payment: PaymentIn | None = None
    voucher_ids: list[uuid.UUID] = []


class BookingUpdate(BaseModel):
    """Seats, prices, discount, status, note. The total follows. Paying,
    moving and cancelling seats have endpoints of their own."""

    status: BookingStatus | None = None
    payer_attends: bool | None = None
    adults: int | None = Field(default=None, ge=0, le=500)
    children: int | None = Field(default=None, ge=0, le=500)
    adult_price: Money | None = None
    child_price: Money | None = None
    currency: Currency | None = None
    discount_amount: Money | None = None
    discount_percent: Decimal | None = Percent()
    total: Money | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class BookingPay(BaseModel):
    """The first version's "mark paid", kept as a thin alias of
    `POST /studio/payments`: the amount is what is due, the account the cash
    jar, the date today. `record=False` marks it paid without a Money line
    (settled outside the book)."""

    amount: Money | None = None
    account_id: uuid.UUID | None = None
    date: dt.date | None = None
    record: bool = True


class BookingMoveIn(BaseModel):
    """To another session; the money stays where it was paid."""

    session_id: uuid.UUID
    note: str | None = Field(default=None, max_length=2000)


class BookingCancel(BaseModel):
    """Part of a group cannot come: that many seats (or those named
    attendees) are cancelled, the total follows, and `refund` writes the
    money given back. Nothing named: the whole booking is cancelled."""

    adults: int = Field(default=0, ge=0, le=500)
    children: int = Field(default=0, ge=0, le=500)
    attendee_ids: list[uuid.UUID] = []
    refund: RefundIn | None = None
    note: str | None = Field(default=None, max_length=2000)


class BookingRead(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    client_id: uuid.UUID
    client_name: str
    client_kind: ClientKind
    # The payer's visits overall, so the roster can say "regular"
    client_visits: int = 0
    client_regular: bool = False
    payer_attends: bool
    status: BookingStatus
    adults: int
    children: int
    seats: int
    cancelled_adults: int
    cancelled_children: int
    adult_price: float | None
    child_price: float | None
    discount_amount: float | None
    discount_percent: float | None
    subtotal: float | None
    total: float | None
    currency: str
    marked_paid: bool
    # Its payments need an invoice: as set, or when the payer is a company
    needs_invoice: bool = False
    payment: PaymentState
    # Settled: by payments and vouchers, by its course block, or marked paid
    paid: bool
    # The first payment line (what the first version linked)
    money_entry_id: uuid.UUID | None
    payments: list[EntryBrief] = []
    vouchers: list[VoucherBrief] = []
    attendees: list[AttendeeRead] = []
    moves: list[MoveRead] = []
    enrollment_id: uuid.UUID | None
    is_makeup: bool
    note: str | None
    created_at: dt.datetime


class BookingResult(BaseModel):
    """A booking after a change, with anything worth telling her: the
    session is full, a Money line was written or deleted."""

    booking: BookingRead
    warning: str | None = None
    message: str | None = None
    # The Money line this request wrote (a payment or a refund)
    entry: EntryBrief | None = None


class SessionDetail(SessionRead):
    bookings: list[BookingRead] = []
    money: list[SessionMoney] = []
    costs: list[EntryBrief] = []
    # After a change: worth telling her (bookings holding money on a session
    # just cancelled)
    warning: str | None = None


class BulkResult(BaseModel):
    session: SessionDetail
    changed: int


# --- Course blocks ------------------------------------------------------------------


class EnrollmentCreate(ClientRef):
    """A block of a course for the payer (`client_id` or a new `name`) and
    the members (default: the payer). Each member is booked on the course's
    next `classes_per_block` sessions from `first_session_id` (or on
    `session_ids`); without either, no class is booked yet. The price is per
    member (the program's unless given), less a discount — or give `total`
    (a family price) and the discount is what it takes."""

    program_id: uuid.UUID
    members: list[ClientRef] = []
    classes_per_block: int | None = Field(default=None, ge=1, le=52)
    price: Money | None = None
    currency: Currency | None = None
    discount_amount: Money | None = None
    discount_percent: Decimal | None = Percent()
    total: Money | None = None
    starts_on: dt.date | None = None
    first_session_id: uuid.UUID | None = None
    session_ids: list[uuid.UUID] | None = None
    note: str | None = Field(default=None, max_length=2000)
    payment: PaymentIn | None = None
    voucher_ids: list[uuid.UUID] = []


class EnrollmentUpdate(BaseModel):
    price: Money | None = None
    discount_amount: Money | None = None
    discount_percent: Decimal | None = Percent()
    total: Money | None = None
    classes_per_block: int | None = Field(default=None, ge=1, le=52)
    starts_on: dt.date | None = None
    status: EnrollmentStatus | None = None
    note: str | None = Field(default=None, max_length=2000)


class MembersIn(BaseModel):
    """More people on a block ("her sister joins"): each is booked on the
    sessions named, or on the block's classes still ahead. The price is per
    member, so the total grows by it (a discount amount stays as it was)."""

    members: list[ClientRef] = Field(min_length=1)
    session_ids: list[uuid.UUID] | None = None


class ClassIn(BaseModel):
    """A class for a member of the block on a session of the same course —
    a make-up unless told otherwise."""

    client_id: uuid.UUID
    session_id: uuid.UUID
    makeup: bool = True


class EnrollmentClass(BaseModel):
    booking_id: uuid.UUID
    session_id: uuid.UUID
    starts_at: dt.datetime
    client_id: uuid.UUID
    status: BookingStatus
    is_makeup: bool


class EnrollmentMemberRead(BaseModel):
    """Classes of one member: used = came or did not show; booked = still
    ahead; left = the block − used; to schedule = the block − used − booked."""

    client_id: uuid.UUID
    name: str
    used: int
    attended: int
    no_shows: int
    booked: int
    cancelled: int
    left: int
    to_schedule: int


class EnrollmentRead(BaseModel):
    id: uuid.UUID
    program: ProgramBrief
    client: ClientBrief
    members: list[EnrollmentMemberRead]
    classes_per_block: int
    price: float | None
    discount_amount: float | None
    discount_percent: float | None
    total: float | None
    currency: str
    payment: PaymentState
    payments: list[EntryBrief] = []
    vouchers: list[VoucherBrief] = []
    classes: list[EnrollmentClass] = []
    starts_on: dt.date
    status: EnrollmentStatus
    note: str | None
    created_at: dt.datetime


class EnrollmentResult(BaseModel):
    enrollment: EnrollmentRead
    warning: str | None = None
    entry: EntryBrief | None = None


# --- Events ---------------------------------------------------------------------------


class EventCreate(ClientRef):
    """A team building or a birthday party in one request: what kind (an
    event program, or just its `event_type` — the program is found or made),
    the session, the booking of whoever orders it (`client_id`, or a new
    `name` — `kind: company` for a firm), the number of people, the price
    (per person, or a `total` for the lump sum), who runs it, the people by
    name if she has them, and an advance taken now."""

    # One or the other; neither is an event of type `other`
    program_id: uuid.UUID | None = None
    event_type: EventType | None = None
    # Null: the date is to be set
    starts_at: dt.datetime | None = None
    ends_at: dt.datetime | None = None
    duration_minutes: int | None = Field(default=None, ge=5, le=24 * 60)
    title: str | None = Field(default=None, max_length=160)
    team_ids: list[uuid.UUID] = []
    # Default: one adult — none when the orderer does not take part (a
    # company never does unless said) and there are children
    adults: int | None = Field(default=None, ge=0, le=500)
    children: int = Field(default=0, ge=0, le=500)
    payer_attends: bool | None = None
    adult_price: Money | None = None
    child_price: Money | None = None
    currency: Currency | None = None
    discount_amount: Money | None = None
    discount_percent: Decimal | None = Percent()
    total: Money | None = None
    # The people coming, by name; the seats grow to hold them
    attendees: list[AttendeeIn] = []
    # Default: when the orderer is a company
    needs_invoice: bool | None = None
    note: str | None = Field(default=None, max_length=4000)
    advance: PaymentIn | None = None


class EventUpdate(ClientRef):
    """One edit for the whole event; a PATCH changes only what it names.

    - The session: `title`, `starts_at` (null: back to "date to be set"),
      `duration_minutes`, `team_ids`, `note`, `status` (`done` marks everyone
      came — it needs a date; `cancelled` cancels the booking and warns about
      the money on it; `planned` opens it again), the kind (`event_type` or
      `program_id`).
    - The booking: `adults`, `children`, `payer_attends`, the prices
      (`adult_price` / `child_price`, or `total` alone for one sum — null
      prices and a null total clear the price), `needs_invoice` (its income
      lines follow), `settled` (nothing more to pay: the advance was all).
    - Who orders it: `client_id` or a new `name` — its payment lines follow.
    """

    title: str | None = Field(default=None, max_length=160)
    starts_at: dt.datetime | None = None
    duration_minutes: int | None = Field(default=None, ge=5, le=24 * 60)
    team_ids: list[uuid.UUID] | None = None
    note: str | None = Field(default=None, max_length=4000)
    status: SessionStatus | None = None
    program_id: uuid.UUID | None = None
    event_type: EventType | None = None
    adults: int | None = Field(default=None, ge=0, le=500)
    children: int | None = Field(default=None, ge=0, le=500)
    payer_attends: bool | None = None
    adult_price: Money | None = None
    child_price: Money | None = None
    total: Money | None = None
    needs_invoice: bool | None = None
    settled: bool | None = None

    @field_validator("title", "note")
    @classmethod
    def _blank_text(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class ParticipantsIn(BaseModel):
    """People coming to an event, by name or from the book. Each one is a
    profile (made from the name when new), so they show in People with the
    event in their history. The seats grow to hold them."""

    participants: list[AttendeeIn] = Field(min_length=1)


class EventRead(BaseModel):
    """An event: its session, the booking that ordered it, what it was
    agreed at and what came in (advances), the costs spent on it and the
    result (paid − costs, per currency)."""

    session: SessionRead
    booking: BookingRead | None
    event_type: EventType | None
    agreed: float | None
    payment: PaymentState | None
    advances: list[EntryBrief] = []
    costs: list[EntryBrief] = []
    money: list[SessionMoney] = []


class EventResult(BaseModel):
    event: EventRead
    warning: str | None = None
    entry: EntryBrief | None = None


# --- Payments ---------------------------------------------------------------------


class PaymentCreate(PaymentIn):
    """A payment for one thing: a booking, a course block, a voucher or a
    sale (exactly one)."""

    booking_id: uuid.UUID | None = None
    enrollment_id: uuid.UUID | None = None
    voucher_id: uuid.UUID | None = None
    sale_id: uuid.UUID | None = None


class RefundCreate(RefundIn):
    """Money given back for one thing (exactly one); at most what was paid."""

    booking_id: uuid.UUID | None = None
    enrollment_id: uuid.UUID | None = None
    voucher_id: uuid.UUID | None = None
    sale_id: uuid.UUID | None = None


class PaymentResult(BaseModel):
    entry: EntryBrief
    target: Literal["booking", "enrollment", "voucher", "sale"]
    target_id: uuid.UUID
    payment: PaymentState
    # e.g. more was paid than it costs (kept, and said)
    warning: str | None = None
