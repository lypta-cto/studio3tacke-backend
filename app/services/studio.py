"""
Studio — the rules a session and a booking follow, the counts the agenda
shows, a participant's stats, and the bridge to Money (a paid booking becomes
an income line).

Kept out of the router so it can be read (and tested) in one place. The
database session is called `db` here and in the router: "session" is a class
session in this module.

Times: stored in UTC, shown in Belgrade's time. A time that arrives without
an offset is Belgrade's (`from_wire`); one read back without an offset — SQLite
in the tests drops it — is UTC (`from_db`).
"""

import datetime as dt
import uuid
from collections import defaultdict
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import Direction, EntryKind, MoneyAccount, MoneyCategory, MoneyEntry
from app.models.studio import (
    Booking,
    BookingStatus,
    ClassSession,
    Participant,
    Program,
    ProgramKind,
    SessionStatus,
)
from app.models.user import User
from app.schemas.studio import (
    BookingPay,
    BookingRead,
    CurrencyAmount,
    ParticipantStats,
    ProgramBrief,
    SessionDetail,
    SessionRead,
    Visit,
)
from app.services import money as money_service
from app.services.money import unprocessable

UTC = dt.UTC

# Three visits make someone a regular
REGULAR_VISITS = 3

# Who runs sessions today; the suggestions start with them
DEFAULT_LEADERS = ["Milica", "Tijana", "Stefan"]

# The Money income category a paid booking lands in, by the program's kind.
# Found by name, so renaming it in Money settings falls back to the first
# income category.
INCOME_CATEGORY = {ProgramKind.WORKSHOP: "Workshop", ProgramKind.COURSE: "Course"}
DEFAULT_ACCOUNT = "Cash jar"


def not_found(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found")


def conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


# --- Time --------------------------------------------------------------------


def from_wire(value: dt.datetime) -> dt.datetime:
    """A time from a request, in UTC; without an offset it is Belgrade's."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=clock.LOCAL_TZ)
    return value.astimezone(UTC)


def from_db(value: dt.datetime) -> dt.datetime:
    """A stored time, in UTC — SQLite hands it back without the offset."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def local(value: dt.datetime) -> dt.datetime:
    """A stored time on Belgrade's clock, the way the page shows it."""
    return from_db(value).astimezone(clock.LOCAL_TZ)


def now_utc() -> dt.datetime:
    return clock.now().astimezone(UTC)


def day_range(start: dt.date, end: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """Belgrade days `start` to `end`, both included, as a UTC half-open range."""
    begin = dt.datetime.combine(start, dt.time(), tzinfo=clock.LOCAL_TZ)
    finish = dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), tzinfo=clock.LOCAL_TZ)
    return begin.astimezone(UTC), finish.astimezone(UTC)


def series_starts(
    first: dt.datetime, count: int, weekdays: list[int] | None, every_weeks: int = 1
) -> list[dt.datetime]:
    """The start of each session of a series, in UTC. The time of day is the
    first one's on Belgrade's clock, so a course at 18:00 stays at 18:00
    across the change to and from summer time."""
    start = from_wire(first).astimezone(clock.LOCAL_TZ)
    days = weekdays or [start.weekday()]
    monday = start.date() - dt.timedelta(days=start.weekday())
    times: list[dt.datetime] = []
    week = 0
    while len(times) < count:
        for weekday in days:
            day = monday + dt.timedelta(weeks=week, days=weekday)
            if day < start.date():
                continue
            at = dt.datetime.combine(day, start.time(), clock.LOCAL_TZ)
            times.append(at.astimezone(UTC))
            if len(times) == count:
                break
        week += every_weeks
    return times


# --- Lookups ------------------------------------------------------------------


async def get_program(db: AsyncSession, program_id: uuid.UUID) -> Program:
    program = await db.get(Program, program_id)
    if program is None:
        raise not_found("Program")
    return program


async def get_session(db: AsyncSession, session_id: uuid.UUID) -> ClassSession:
    found = await db.get(ClassSession, session_id)
    if found is None:
        raise not_found("Session")
    return found


async def get_participant(db: AsyncSession, participant_id: uuid.UUID) -> Participant:
    participant = await db.get(Participant, participant_id)
    if participant is None:
        raise not_found("Participant")
    return participant


async def get_booking(db: AsyncSession, booking_id: uuid.UUID) -> Booking:
    booking = await db.get(Booking, booking_id)
    if booking is None:
        raise not_found("Booking")
    return booking


async def count_sessions_of(db: AsyncSession, program_id: uuid.UUID) -> int:
    return (
        await db.scalar(
            select(func.count())
            .select_from(ClassSession)
            .where(ClassSession.program_id == program_id)
        )
        or 0
    )


async def count_bookings(
    db: AsyncSession,
    *,
    session_id: uuid.UUID | None = None,
    participant_id: uuid.UUID | None = None,
) -> int:
    query = select(func.count()).select_from(Booking)
    if session_id is not None:
        query = query.where(Booking.session_id == session_id)
    if participant_id is not None:
        query = query.where(Booking.participant_id == participant_id)
    return await db.scalar(query) or 0


def plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


# --- Sessions -------------------------------------------------------------------


def check_times(starts_at: dt.datetime, ends_at: dt.datetime) -> None:
    if from_db(ends_at) <= from_db(starts_at):
        raise unprocessable("A session ends after it starts")


def effective_capacity(found: ClassSession, program: Program) -> int | None:
    return found.capacity if found.capacity is not None else program.capacity


async def session_reads(db: AsyncSession, sessions: list[ClassSession]) -> list[SessionRead]:
    """Sessions with their program and their counts: places taken (every
    booking not cancelled), attended, no-shows, paid, attended but unpaid."""
    if not sessions:
        return []
    ids = [s.id for s in sessions]
    programs = {
        p.id: p
        for p in (
            await db.execute(
                select(Program).where(Program.id.in_({s.program_id for s in sessions}))
            )
        ).scalars()
    }

    counts: dict[uuid.UUID, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    rows = await db.execute(
        select(Booking.session_id, Booking.status, Booking.paid, func.count())
        .where(Booking.session_id.in_(ids))
        .group_by(Booking.session_id, Booking.status, Booking.paid)
    )
    for session_id, booking_status, paid, number in rows:
        bucket = counts[session_id]
        booking_status = BookingStatus(booking_status)
        if booking_status != BookingStatus.CANCELLED:
            bucket["taken"] += number
            if paid:
                bucket["paid"] += number
        if booking_status == BookingStatus.ATTENDED:
            bucket["attended"] += number
            if not paid:
                bucket["unpaid"] += number
        if booking_status == BookingStatus.NO_SHOW:
            bucket["no_show"] += number

    reads = []
    for found in sessions:
        program = programs[found.program_id]
        bucket = counts.get(found.id, {})
        reads.append(
            SessionRead(
                id=found.id,
                program_id=found.program_id,
                program=ProgramBrief.model_validate(program),
                title=found.title,
                starts_at=local(found.starts_at),
                ends_at=local(found.ends_at),
                capacity=found.capacity,
                effective_capacity=effective_capacity(found, program),
                led_by=found.led_by,
                note=found.note,
                status=found.status,
                taken=bucket.get("taken", 0),
                attended=bucket.get("attended", 0),
                no_show=bucket.get("no_show", 0),
                paid=bucket.get("paid", 0),
                unpaid=bucket.get("unpaid", 0),
            )
        )
    return reads


async def session_detail(db: AsyncSession, found: ClassSession) -> SessionDetail:
    [read] = await session_reads(db, [found])
    bookings = list(
        (await db.execute(select(Booking).where(Booking.session_id == found.id))).scalars()
    )
    # By name: the roster is read down when taking attendance
    roster = sorted(await booking_reads(db, bookings), key=lambda b: b.participant_name.lower())
    return SessionDetail(**read.model_dump(), bookings=roster)


async def capacity_warning(db: AsyncSession, found: ClassSession) -> str | None:
    """Over capacity is allowed — she decides who squeezes in — but said."""
    program = await db.get(Program, found.program_id)
    capacity = effective_capacity(found, program)
    if capacity is None:
        return None
    taken = (
        await db.scalar(
            select(func.count())
            .select_from(Booking)
            .where(Booking.session_id == found.id, Booking.status != BookingStatus.CANCELLED)
        )
        or 0
    )
    if taken > capacity:
        return f"Over capacity: {taken} people for {plural(capacity, 'place')}"
    return None


# --- Participants ------------------------------------------------------------------


async def participant_stats(
    db: AsyncSession, participant_ids: list[uuid.UUID]
) -> dict[uuid.UUID, ParticipantStats]:
    """Visits (attended), bookings (not cancelled), no-shows, first and last
    visit, the next session they are booked on, the programs they came to,
    what they paid per currency, and whether they are a regular. One query
    over their bookings; summed here."""
    stats = {pid: ParticipantStats() for pid in participant_ids}
    if not participant_ids:
        return stats

    rows = await db.execute(
        select(
            Booking.participant_id,
            Booking.status,
            Booking.paid,
            Booking.price,
            Booking.currency,
            ClassSession.starts_at,
            ClassSession.status,
            Program.name,
        )
        .join(ClassSession, ClassSession.id == Booking.session_id)
        .join(Program, Program.id == ClassSession.program_id)
        .where(Booking.participant_id.in_(participant_ids))
    )

    now = now_utc()
    programs: dict[uuid.UUID, list[str]] = defaultdict(list)
    paid: dict[uuid.UUID, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

    for pid, booking_status, is_paid, price, currency, starts_at, session_status, name in rows:
        s = stats[pid]
        booking_status = BookingStatus(booking_status)
        starts_at = from_db(starts_at)
        if booking_status != BookingStatus.CANCELLED:
            s.bookings += 1
        if booking_status == BookingStatus.NO_SHOW:
            s.no_shows += 1
        if booking_status == BookingStatus.ATTENDED:
            s.visits += 1
            s.first_visit = min(s.first_visit or starts_at, starts_at)
            s.last_visit = max(s.last_visit or starts_at, starts_at)
            if name not in programs[pid]:
                programs[pid].append(name)
        if (
            booking_status == BookingStatus.BOOKED
            and SessionStatus(session_status) == SessionStatus.PLANNED
            and starts_at >= now
        ):
            s.upcoming += 1
            s.next_session = min(s.next_session or starts_at, starts_at)
        if is_paid and price is not None and booking_status != BookingStatus.CANCELLED:
            paid[pid][currency] += Decimal(price)

    for pid, s in stats.items():
        s.regular = s.visits >= REGULAR_VISITS
        s.programs = programs.get(pid, [])
        s.paid = [
            CurrencyAmount(currency=currency, amount=float(amount))
            for currency, amount in sorted(paid.get(pid, {}).items(), key=lambda i: i[0] != "RSD")
        ]
        for field in ("first_visit", "last_visit", "next_session"):
            value = getattr(s, field)
            if value is not None:
                setattr(s, field, local(value))
    return stats


async def history(db: AsyncSession, participant_id: uuid.UUID) -> list[Visit]:
    """Every booking of theirs, newest session first."""
    rows = await db.execute(
        select(Booking, ClassSession, Program)
        .join(ClassSession, ClassSession.id == Booking.session_id)
        .join(Program, Program.id == ClassSession.program_id)
        .where(Booking.participant_id == participant_id)
        .order_by(ClassSession.starts_at.desc())
    )
    return [
        Visit(
            booking_id=booking.id,
            session_id=found.id,
            starts_at=local(found.starts_at),
            program_id=program.id,
            program_name=program.name,
            program_color=program.color,
            title=found.title,
            session_status=found.status,
            status=booking.status,
            price=None if booking.price is None else float(booking.price),
            currency=booking.currency,
            paid=booking.paid,
            money_entry_id=booking.money_entry_id,
        )
        for booking, found, program in rows
    ]


def matches(participant: Participant, needle: str) -> bool:
    """`q` in the name, phone, e-mail, Instagram handle or a tag."""
    needle = needle.strip().lower()
    if not needle:
        return True
    fields = [participant.name, participant.phone, participant.email, participant.instagram]
    return any(needle in (value or "").lower() for value in fields) or any(
        needle in tag for tag in participant.tags or []
    )


# --- Bookings ------------------------------------------------------------------------


async def booking_reads(db: AsyncSession, bookings: list[Booking]) -> list[BookingRead]:
    if not bookings:
        return []
    ids = list({b.participant_id for b in bookings})
    people = {
        p.id: p
        for p in (await db.execute(select(Participant).where(Participant.id.in_(ids)))).scalars()
    }
    stats = await participant_stats(db, ids)
    return [
        BookingRead(
            id=b.id,
            session_id=b.session_id,
            participant_id=b.participant_id,
            participant_name=people[b.participant_id].name,
            participant_visits=stats[b.participant_id].visits,
            participant_regular=stats[b.participant_id].regular,
            status=b.status,
            price=None if b.price is None else float(b.price),
            currency=b.currency,
            paid=b.paid,
            money_entry_id=b.money_entry_id,
            note=b.note,
            created_at=b.created_at,
        )
        for b in bookings
    ]


async def booking_read(db: AsyncSession, booking: Booking) -> BookingRead:
    [read] = await booking_reads(db, [booking])
    return read


async def income_category(db: AsyncSession, kind: ProgramKind) -> MoneyCategory:
    """Workshop or Course by the program's kind; the first income category
    when that one is gone or archived."""
    await money_service.ensure_categories(db)
    wanted = INCOME_CATEGORY[kind]
    active = (
        select(MoneyCategory)
        .where(MoneyCategory.direction == Direction.INCOME, MoneyCategory.archived.is_(False))
        .order_by(MoneyCategory.sort_order, MoneyCategory.name)
    )
    category = await db.scalar(
        active.where(func.lower(MoneyCategory.name) == wanted.lower()).limit(1)
    )
    category = category or await db.scalar(active.limit(1))
    if category is None:
        raise unprocessable("There is no income category in Money to put this payment in")
    return category


async def default_account(db: AsyncSession) -> MoneyAccount:
    """The cash jar — workshops are mostly paid in cash; the first account
    in use when it is gone or archived."""
    await money_service.ensure_accounts(db)
    active = (
        select(MoneyAccount)
        .where(MoneyAccount.archived.is_(False))
        .order_by(MoneyAccount.sort_order, MoneyAccount.name)
    )
    account = await db.scalar(
        active.where(func.lower(MoneyAccount.name) == DEFAULT_ACCOUNT.lower()).limit(1)
    )
    account = account or await db.scalar(active.limit(1))
    if account is None:
        raise unprocessable("There is no account in Money to put this payment in")
    return account


def money_note(program: Program, found: ClassSession) -> str:
    """ "Studio · Wheel throwing · Thu 10 Dec 18:00" — where the line came from."""
    at = local(found.starts_at)
    name = found.title or program.name
    return f"Studio · {name} · {at:%a} {at.day} {at:%b %H:%M}"


async def pay(
    db: AsyncSession, booking: Booking, payload: BookingPay, user: User
) -> MoneyEntry | None:
    """Marks a booking paid and, unless told not to, writes the income line
    in Money: the booking's price (or the amount given) in its currency,
    category Workshop or Course by the program's kind, the cash jar unless
    another account is named, dated on the session's day, the participant as
    the counterparty. The line follows Money's own rules."""
    if booking.paid:
        raise conflict("Already marked paid")
    if booking.status == BookingStatus.CANCELLED:
        raise unprocessable("This booking is cancelled")

    found = await get_session(db, booking.session_id)
    program = await get_program(db, found.program_id)
    participant = await get_participant(db, booking.participant_id)

    amount = payload.amount if payload.amount is not None else booking.price
    if payload.record:
        if not amount:
            raise unprocessable(
                f"Set a price for {participant.name} first — or give the amount paid"
            )
        account = (
            await money_service.get_account(db, payload.account_id)
            if payload.account_id is not None
            else await default_account(db)
        )
        category = await income_category(db, program.kind)
        entry = MoneyEntry(
            date=payload.date or local(found.starts_at).date(),
            kind=EntryKind.INCOME,
            amount=amount,
            currency=booking.currency,
            account_id=account.id,
            category_id=category.id,
            counterparty=participant.name,
            note=money_note(program, found),
            created_by_id=user.id,
        )
        await money_service.apply_rules(
            db,
            entry,
            {"date", "kind", "amount", "currency", "account_id", "category_id"},
            creating=True,
        )
        db.add(entry)
        await db.flush()
        booking.money_entry_id = entry.id
    else:
        entry = None

    if booking.price is None and amount:
        booking.price = amount
    booking.paid = True
    await db.flush()
    return entry


async def unpay(db: AsyncSession, booking: Booking) -> str | None:
    """Unmarks a payment. The Money line it wrote goes with it — the toggle
    is how a wrong tap is undone, and a line left behind would be counted
    again the next time it is marked paid. Says so in the message."""
    if not booking.paid:
        raise conflict("Not marked paid")
    message = None
    if booking.money_entry_id is not None:
        entry = await db.get(MoneyEntry, booking.money_entry_id)
        if entry is not None:
            message = (
                f"Its Money line ({entry.amount:,.0f} {entry.currency}, "
                f"{entry.date.day} {entry.date:%b}) was deleted with it"
            )
            await db.delete(entry)
    booking.money_entry_id = None
    booking.paid = False
    await db.flush()
    return message


async def leaders(db: AsyncSession) -> list[str]:
    """Milica, Tijana, Stefan, then anyone else typed before, most used first."""
    rows = await db.execute(
        select(ClassSession.led_by, func.count())
        .where(ClassSession.led_by.is_not(None))
        .group_by(ClassSession.led_by)
        .order_by(func.count().desc())
    )
    names = list(DEFAULT_LEADERS)
    seen = {name.lower() for name in names}
    for name, _ in rows:
        if name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names
