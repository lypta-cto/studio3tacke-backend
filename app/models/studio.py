"""
Studio — what Milica offers, when it happens and who comes.

- A **program** is something she offers: a one-off workshop ("Wheel
  throwing", a kids' birthday, a team building) or a multi-week course.
- A **session** is one occurrence of a program on a day and time; a course
  is a program with many sessions.
- A **participant** is a profile she keeps — participants never get an
  account. Their visits, last visit and whether they are a regular are
  worked out from their bookings (`app/services/studio.py`), never stored.
- A **booking** puts a participant on a session and records what happened
  (booked, attended, no-show, cancelled) and whether they paid. Marking a
  booking paid writes an income line in Money and links it here.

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
    WORKSHOP = "workshop"  # one-off: "radionica", a birthday, a team building
    COURSE = "course"  # weeks of sessions: "kurs"


class SessionStatus(enum.StrEnum):
    PLANNED = "planned"
    DONE = "done"
    CANCELLED = "cancelled"


class BookingStatus(enum.StrEnum):
    BOOKED = "booked"
    ATTENDED = "attended"
    NO_SHOW = "no_show"
    CANCELLED = "cancelled"


class Program(UUIDMixin, TimestampMixin, Base):
    """Something the studio offers. Its price, capacity and length are the
    defaults a new session and a new booking start from."""

    __tablename__ = "studio_programs"

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[ProgramKind] = mapped_column(
        _enum(ProgramKind, "studio_program_kind"), default=ProgramKind.WORKSHOP, nullable=False
    )

    # Per person: a workshop's price, a course's monthly fee
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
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

    starts_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False
    )
    ends_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # Null: the program's capacity
    capacity: Mapped[int | None] = mapped_column(Integer)
    # Who runs it, as she writes it: Milica, Tijana, Stefan
    led_by: Mapped[str | None] = mapped_column(String(120))
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[SessionStatus] = mapped_column(
        _enum(SessionStatus, "studio_session_status"),
        default=SessionStatus.PLANNED,
        nullable=False,
    )


class Participant(UUIDMixin, TimestampMixin, Base):
    """Someone who comes to the studio. A profile Milica keeps, not an
    account: nobody signs in as a participant."""

    __tablename__ = "studio_participants"

    name: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    phone: Mapped[str | None] = mapped_column(String(60))
    email: Mapped[str | None] = mapped_column(String(255))
    instagram: Mapped[str | None] = mapped_column(String(120))
    birthday: Mapped[dt.date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    # Free words: "kids", "company", "friend of Lara"
    tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    # How they found the studio: "Instagram", "a friend", "voucher"
    source: Mapped[str | None] = mapped_column(String(120))
    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class Booking(UUIDMixin, TimestampMixin, Base):
    """A participant on a session: whether they came, what they owe, and the
    Money line their payment became."""

    __tablename__ = "studio_bookings"
    __table_args__ = (
        UniqueConstraint("session_id", "participant_id", name="uq_studio_booking_participant"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_sessions.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # RESTRICT: someone with visits is archived, not deleted
    participant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_participants.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    status: Mapped[BookingStatus] = mapped_column(
        _enum(BookingStatus, "studio_booking_status"),
        default=BookingStatus.BOOKED,
        nullable=False,
    )

    # What this person pays for this session; starts from the program's price
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    paid: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The income line in Money the payment became. Deleting that line in
    # Money leaves the booking paid, with no line.
    money_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("money_entries.id", ondelete="SET NULL"), index=True
    )
    note: Mapped[str | None] = mapped_column(Text)
