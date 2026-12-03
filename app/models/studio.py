"""
Studio — what Milica offers, when it happens, who comes and who pays.

- A **program** is something she offers: a one-off **workshop**, a
  **course** (paid per block of 4 classes), an **event** (a team building, a
  birthday party) or a **service** (kiln firing for someone). It carries the
  prices a booking starts from: per adult and per child.
- A **session** is one occurrence of a program on a day and time; a course
  is a program with many sessions. Who ran it is one or more of the team
  (`studio_session_team`). Moving a session with people on it keeps where it
  was first planned (`rescheduled_from`).
- A **client** is a profile she keeps — a person or a company, never an
  account. Their visits, moves, payments and whether they are a regular are
  worked out on every read (`app/services/clients.py`), never stored.
- A **booking** is a group order on a session: one **payer** and a number of
  seats (adults, children) at a price per seat, less a discount — "Jovana
  came with 3 friends, paid 20 000 = 5 × 4 000". The others may be named
  (**attendees**). Moving it to another session keeps a history row
  (**booking moves**) and leaves its money where it was paid. Its payments
  are Money lines pointing at it (`money_entries.booking_id`); a voucher
  redeemed on it covers a seat with no new money.
- A **course block** (enrollment) is 4 classes of a course bought at once,
  for one or more people (a mother and two daughters at a family price).
  Each class is a booking on a course session pointing at the block, so a
  missed class can be made up on another session of the same course.

Workspace-wide rows: there is one studio, so no owner column.
"""

import datetime as dt
import enum
import uuid
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


def _enum(enum_cls: type[enum.Enum], name: str) -> Enum:
    return Enum(enum_cls, name=name, values_callable=lambda cls: [m.value for m in cls])


class ProgramKind(enum.StrEnum):
    WORKSHOP = "workshop"  # one-off: "radionica"
    COURSE = "course"  # paid per block of 4 classes: "kurs"
    EVENT = "event"  # a team building or a birthday party, for one payer
    SERVICE = "service"  # kiln firing for someone ("uslužno pečenje"), one-off


class EventType(enum.StrEnum):
    TEAM_BUILDING = "team_building"
    BIRTHDAY = "birthday"
    OTHER = "other"


class SessionStatus(enum.StrEnum):
    PLANNED = "planned"
    DONE = "done"
    CANCELLED = "cancelled"


class BookingStatus(enum.StrEnum):
    BOOKED = "booked"
    ATTENDED = "attended"
    NO_SHOW = "no_show"
    CANCELLED = "cancelled"


class ClientKind(enum.StrEnum):
    PERSON = "person"
    COMPANY = "company"


class Channel(enum.StrEnum):
    """How someone found the studio — and how a voucher was bought."""

    INSTAGRAM = "instagram"
    WEBSITE = "website"
    RECOMMENDATION = "recommendation"
    WALK_IN = "walk_in"
    OTHER = "other"


class EnrollmentStatus(enum.StrEnum):
    ACTIVE = "active"
    FINISHED = "finished"
    CANCELLED = "cancelled"


class Program(UUIDMixin, TimestampMixin, Base):
    """Something the studio offers. Its prices, capacity and length are the
    defaults a new session and a new booking start from."""

    __tablename__ = "studio_programs"

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[ProgramKind] = mapped_column(
        _enum(ProgramKind, "studio_program_kind"), default=ProgramKind.WORKSHOP, nullable=False
    )
    # Events only: what kind of event, for the income category it lands in
    event_type: Mapped[EventType | None] = mapped_column(_enum(EventType, "studio_event_type"))

    # Per adult seat: a workshop's price, a course's block, an event's price
    # per person. Per child seat when it differs (null: the adult price).
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    child_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    # Courses: how many classes a block buys (4 weeks = 4 classes)
    classes_per_block: Mapped[int | None] = mapped_column(Integer)
    capacity: Mapped[int | None] = mapped_column(Integer)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=120, nullable=False)

    description: Mapped[str | None] = mapped_column(Text)
    # A Tailwind palette name ("emerald"), like Money's categories
    color: Mapped[str | None] = mapped_column(String(30))

    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class ClassSession(UUIDMixin, TimestampMixin, Base):
    """One occurrence of a program. Times are stored in UTC and shown in
    Belgrade's time. (Named `studio_sessions` — "session" already means a
    database session and a sign-in session here.)"""

    __tablename__ = "studio_sessions"

    # RESTRICT: a program with sessions is archived, not deleted
    program_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_programs.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    # Shown instead of the program's name when set: "Lena's 7th birthday"
    title: Mapped[str | None] = mapped_column(String(160))

    # Null: the date is to be set — a birthday booked before the day is
    # agreed. Listed under "to schedule"; setting it later is an edit.
    starts_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Where it was first planned, once it was moved with people on it:
    # "moved from 12 Oct to 9 Nov"
    rescheduled_from: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # The planned length while the date is to be set ("three hours, the day
    # to agree"); a dated session's length is its end − start
    duration_minutes: Mapped[int | None] = mapped_column(Integer)

    # Null: the program's capacity
    capacity: Mapped[int | None] = mapped_column(Integer)
    # Free text for someone not on the team (a guest teacher); the team who
    # ran it is `studio_session_team`
    led_by: Mapped[str | None] = mapped_column(String(120))
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[SessionStatus] = mapped_column(
        _enum(SessionStatus, "studio_session_status"),
        default=SessionStatus.PLANNED,
        nullable=False,
    )


class Client(UUIDMixin, TimestampMixin, Base):
    """Someone who comes to the studio, pays, or buys a voucher — a person or
    a company. A profile Milica keeps, not an account."""

    __tablename__ = "studio_clients"

    kind: Mapped[ClientKind] = mapped_column(
        _enum(ClientKind, "studio_client_kind"),
        default=ClientKind.PERSON,
        server_default="person",
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    phone: Mapped[str | None] = mapped_column(String(60))
    email: Mapped[str | None] = mapped_column(String(255))
    instagram: Mapped[str | None] = mapped_column(String(120))
    # Companies: PIB, for the invoice
    tax_id: Mapped[str | None] = mapped_column(String(20))
    birthday: Mapped[dt.date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    # Free words: "kids", "company", "friend of Lara"
    tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    # How they found the studio
    channel: Mapped[Channel | None] = mapped_column(_enum(Channel, "studio_channel"))
    # …in her words, when there is more to say: "Lara's sister"
    source: Mapped[str | None] = mapped_column(String(120))
    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class Enrollment(UUIDMixin, TimestampMixin, Base):
    """A course block: `classes_per_block` classes of a course, bought at once
    by a payer for one or more members, at a price (a family price is a
    discount). Each class is a booking pointing here; classes used and left
    are counted from those bookings."""

    __tablename__ = "studio_enrollments"

    program_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_programs.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    classes_per_block: Mapped[int] = mapped_column(Integer, default=4, nullable=False)
    # Per member; the program's price when the block was made
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    discount_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    discount_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    # price × members − discount; null while there is no price
    total: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    starts_on: Mapped[dt.date] = mapped_column(Date, index=True, nullable=False)
    status: Mapped[EnrollmentStatus] = mapped_column(
        _enum(EnrollmentStatus, "studio_enrollment_status"),
        default=EnrollmentStatus.ACTIVE,
        nullable=False,
    )
    note: Mapped[str | None] = mapped_column(Text)


class EnrollmentMember(UUIDMixin, Base):
    """Who a block is for. The payer may be one of them, or not (a mother
    paying for her daughters)."""

    __tablename__ = "studio_enrollment_members"
    __table_args__ = (
        UniqueConstraint("enrollment_id", "client_id", name="uq_studio_enrollment_member"),
    )

    enrollment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_enrollments.id", ondelete="CASCADE"), index=True, nullable=False
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True, nullable=False
    )


class Booking(UUIDMixin, TimestampMixin, Base):
    """A group order on a session: the payer, the seats, the price, what
    happened (booked, attended, no-show, cancelled). Payments are Money lines
    pointing here; what is still due is worked out from them."""

    __tablename__ = "studio_bookings"
    __table_args__ = (UniqueConstraint("session_id", "client_id", name="uq_studio_booking_client"),)

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_sessions.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # The payer. RESTRICT: someone with visits is archived, not deleted
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    # The payer is one of the seats (false: a parent paying for a child, a
    # company paying for its team)
    payer_attends: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    status: Mapped[BookingStatus] = mapped_column(
        _enum(BookingStatus, "studio_booking_status"),
        default=BookingStatus.BOOKED,
        nullable=False,
    )

    # Seats still booked; a partial cancellation moves seats to cancelled_*
    adults: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    children: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    cancelled_adults: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    cancelled_children: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    # Per seat; they start from the program's prices
    adult_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    child_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    # One or the other (or neither)
    discount_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    discount_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    # seats × prices − discount, kept in step by the service; null while
    # there is no price
    total: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    # Settled with no line in the book (paid long ago, a favour). Payments
    # and vouchers settle a booking on their own.
    marked_paid: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Its payments need an invoice (null: when the payer is a company). An
    # event's orderer decides it once; each payment line carries it
    needs_invoice: Mapped[bool | None] = mapped_column(Boolean)

    # A class of a course block: paid by the block, not here
    enrollment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_enrollments.id", ondelete="CASCADE"), index=True
    )
    # A class made up outside the block's planned sessions
    is_makeup: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text)


class BookingAttendee(UUIDMixin, TimestampMixin, Base):
    """Someone named on a group booking besides the payer. Names are optional
    but they are how she will contact people later. `status` null: the
    booking's."""

    __tablename__ = "studio_booking_attendees"
    __table_args__ = (
        UniqueConstraint("booking_id", "client_id", name="uq_studio_booking_attendee"),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_bookings.id", ondelete="CASCADE"), index=True, nullable=False
    )
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    child: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[BookingStatus | None] = mapped_column(
        _enum(BookingStatus, "studio_booking_status")
    )


class BookingMove(UUIDMixin, TimestampMixin, Base):
    """A booking moved to another session: "Marija and a friend paid in
    October, moved to November". The money stays where it was paid; this
    row is the history."""

    __tablename__ = "studio_booking_moves"

    booking_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_bookings.id", ondelete="CASCADE"), index=True, nullable=False
    )
    from_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_sessions.id", ondelete="SET NULL"), index=True
    )
    to_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_sessions.id", ondelete="SET NULL"), index=True
    )
    # When the sessions were, as they were then (sessions move and go too)
    from_starts_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    to_starts_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
