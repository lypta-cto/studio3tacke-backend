"""Studio — programs, sessions, participants and bookings.

Times on the wire are ISO with Belgrade's offset ("2026-12-10T18:00:00+01:00"):
the API turns every stored time into the studio's own before it leaves, so the
page can show the wall-clock time as written. A time sent without an offset is
read as Belgrade's.
"""

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models.studio import BookingStatus, ProgramKind, SessionStatus
from app.schemas.common import Currency, Money


def _blank_is_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class CurrencyAmount(BaseModel):
    currency: str
    amount: float


# --- Programs ---------------------------------------------------------------


class ProgramFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    kind: ProgramKind | None = None
    price: Money | None = None
    currency: Currency | None = None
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
    name: str = Field(min_length=1, max_length=120)
    kind: ProgramKind


class ProgramUpdate(ProgramFields):
    """A PATCH changes only what it names."""


class ProgramRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: ProgramKind
    price: Decimal | None
    currency: str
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

    @field_serializer("price")
    def _number(self, value: Decimal | None) -> float | None:
        return None if value is None else float(value)


# --- Sessions ---------------------------------------------------------------


class SessionFields(BaseModel):
    program_id: uuid.UUID | None = None
    title: str | None = Field(default=None, max_length=160)
    starts_at: dt.datetime | None = None
    ends_at: dt.datetime | None = None
    capacity: int | None = Field(default=None, ge=1, le=500)
    led_by: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=4000)
    status: SessionStatus | None = None

    @field_validator("title", "led_by", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class SessionCreate(SessionFields):
    """A missing end is the start plus `duration_minutes`, or the program's
    length."""

    program_id: uuid.UUID
    starts_at: dt.datetime
    duration_minutes: int | None = Field(default=None, ge=5, le=24 * 60)


class SessionUpdate(SessionFields):
    """A PATCH changes only what it names. Moving the start without an end
    moves the end with it, keeping the length."""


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


class ProgramBrief(BaseModel):
    """What a session row needs of its program."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: ProgramKind
    color: str | None
    price: Decimal | None
    currency: str

    @field_serializer("price")
    def _number(self, value: Decimal | None) -> float | None:
        return None if value is None else float(value)


class SessionRead(BaseModel):
    id: uuid.UUID
    program_id: uuid.UUID
    program: ProgramBrief
    title: str | None
    starts_at: dt.datetime
    ends_at: dt.datetime
    # As set on the session (null: the program's) and as it applies
    capacity: int | None
    effective_capacity: int | None
    led_by: str | None
    note: str | None
    status: SessionStatus
    # Places taken: every booking that is not cancelled
    taken: int = 0
    attended: int = 0
    no_show: int = 0
    paid: int = 0
    # Attended but not paid
    unpaid: int = 0


class SessionPage(BaseModel):
    """A list of sessions — the agenda's week, or a program's schedule."""

    start: dt.date
    end: dt.date
    sessions: list[SessionRead]


class Overview(BaseModel):
    """The agenda's range: its sessions and what they add up to."""

    start: dt.date
    end: dt.date
    sessions: list[SessionRead]
    session_count: int
    taken: int
    capacity: int
    unpaid: int


# --- Participants -----------------------------------------------------------


class ParticipantFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    phone: str | None = Field(default=None, max_length=60)
    email: str | None = Field(default=None, max_length=255)
    instagram: str | None = Field(default=None, max_length=120)
    birthday: dt.date | None = None
    notes: str | None = Field(default=None, max_length=8000)
    tags: list[str] | None = None
    source: str | None = Field(default=None, max_length=120)
    archived: bool | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("phone", "email", "notes", "source")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)

    @field_validator("instagram")
    @classmethod
    def _handle(cls, value: str | None) -> str | None:
        """ "@lara.k", "lara.k" and "https://instagram.com/lara.k/" are one handle."""
        value = _blank_is_none(value)
        if value is None:
            return None
        value = value.rstrip("/").rsplit("/", 1)[-1] if "instagram.com" in value else value
        return value.lstrip("@") or None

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


class ParticipantCreate(ParticipantFields):
    name: str = Field(min_length=1, max_length=160)


class ParticipantUpdate(ParticipantFields):
    """A PATCH changes only what it names."""


class ParticipantStats(BaseModel):
    """Worked out from the bookings on every read, never stored."""

    visits: int = 0  # attended
    bookings: int = 0  # not cancelled
    no_shows: int = 0
    upcoming: int = 0  # booked on a planned session still ahead
    first_visit: dt.datetime | None = None
    last_visit: dt.datetime | None = None
    next_session: dt.datetime | None = None
    programs: list[str] = []
    paid: list[CurrencyAmount] = []
    regular: bool = False


class ParticipantRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    phone: str | None
    email: str | None
    instagram: str | None
    birthday: dt.date | None
    notes: str | None
    tags: list[str]
    source: str | None
    archived: bool
    created_at: dt.datetime
    stats: ParticipantStats = ParticipantStats()


class Visit(BaseModel):
    """One booking in a participant's history."""

    booking_id: uuid.UUID
    session_id: uuid.UUID
    starts_at: dt.datetime
    program_id: uuid.UUID
    program_name: str
    program_color: str | None
    title: str | None
    session_status: SessionStatus
    status: BookingStatus
    price: float | None
    currency: str
    paid: bool
    money_entry_id: uuid.UUID | None


class ParticipantDetail(ParticipantRead):
    history: list[Visit] = []


# --- Bookings ---------------------------------------------------------------


class BookingCreate(BaseModel):
    """Someone already in the book (`participant_id`), or someone new by
    `name` — a new profile is made for them, with the phone if given."""

    participant_id: uuid.UUID | None = None
    name: str | None = Field(default=None, max_length=160)
    phone: str | None = Field(default=None, max_length=60)
    status: BookingStatus = BookingStatus.BOOKED
    price: Money | None = None
    currency: Currency | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("name", "phone", "note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class BookingUpdate(BaseModel):
    """Status, price and note; paying has its own endpoint."""

    status: BookingStatus | None = None
    price: Money | None = None
    currency: Currency | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("note")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _blank_is_none(value)


class BookingPay(BaseModel):
    """Everything is optional: the amount is the booking's price, the account
    the cash jar, the date the session's day. `record=False` marks it paid
    without a Money line (paid with a voucher already in the book)."""

    amount: Money | None = None
    account_id: uuid.UUID | None = None
    date: dt.date | None = None
    record: bool = True


class BookingRead(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    participant_id: uuid.UUID
    participant_name: str
    # The participant's visits overall, so the roster can say "regular"
    participant_visits: int = 0
    participant_regular: bool = False
    status: BookingStatus
    price: float | None
    currency: str
    paid: bool
    money_entry_id: uuid.UUID | None
    note: str | None
    created_at: dt.datetime


class BookingResult(BaseModel):
    """A booking after a change, with anything worth telling her: the
    session is full, the Money line was deleted with the payment."""

    booking: BookingRead
    warning: str | None = None
    message: str | None = None


class SessionDetail(SessionRead):
    bookings: list[BookingRead] = []


class BulkResult(BaseModel):
    session: SessionDetail
    changed: int
