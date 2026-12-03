"""
Studio — the rules a session and a booking follow, the counts the agenda
shows, and the flows: book a group (with a payment and vouchers at once),
move a booking, cancel part of a group with a refund.

Kept out of the router so it can be read (and tested) in one place. The
database session is called `db` here and in the router: "session" is a class
session in this module.

Times: stored in UTC, shown in Belgrade's time. A time that arrives without
an offset is Belgrade's (`from_wire`); one read back without an offset — SQLite
in the tests drops it — is UTC (`from_db`).

Money: a booking's total is seats × price per seat − discount, kept in step
here. What was paid is never stored on it — see `app/services/payments.py`.
"""

import datetime as dt
import uuid
from collections import defaultdict
from decimal import ROUND_CEILING, Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import EntryKind, MoneyEntry
from app.models.sales import Voucher
from app.models.studio import (
    Booking,
    BookingAttendee,
    BookingMove,
    BookingStatus,
    ClassSession,
    Client,
    ClientKind,
    Program,
    ProgramKind,
    SessionStatus,
)
from app.models.team import DEFAULT_TEAM
from app.schemas.studio import (
    AttendeeIn,
    AttendeeRead,
    BookingCancel,
    BookingCreate,
    BookingPay,
    BookingRead,
    EntryBrief,
    MoveRead,
    PaymentIn,
    ProgramBrief,
    RefundIn,
    SessionDetail,
    SessionMoney,
    SessionRead,
    VoucherBrief,
)
from app.services import clients as client_service
from app.services import payments
from app.services import team as team_service
from app.services import vouchers as voucher_service
from app.services.money import unprocessable

UTC = dt.UTC
ZERO = Decimal(0)
CENT = Decimal("0.01")


def not_found(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found")


def conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def plural(count: int, word: str, many: str | None = None) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {many or word + 's'}"


def number(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def first_of(*values):
    return next((value for value in values if value is not None), None)


# --- Time --------------------------------------------------------------------


def from_wire(value: dt.datetime) -> dt.datetime:
    """A time from a request, in UTC; without an offset it is Belgrade's."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=clock.LOCAL_TZ)
    return value.astimezone(UTC)


def from_db(value: dt.datetime | None) -> dt.datetime | None:
    """A stored time, in UTC — SQLite hands it back without the offset.
    Null stays null (a session whose date is to be set)."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def local(value: dt.datetime | None) -> dt.datetime | None:
    """A stored time on Belgrade's clock, the way the page shows it."""
    return None if value is None else from_db(value).astimezone(clock.LOCAL_TZ)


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


async def get_booking(db: AsyncSession, booking_id: uuid.UUID) -> Booking:
    booking = await db.get(Booking, booking_id)
    if booking is None:
        raise not_found("Booking")
    return booking


async def get_attendee(db: AsyncSession, attendee_id: uuid.UUID) -> BookingAttendee:
    attendee = await db.get(BookingAttendee, attendee_id)
    if attendee is None:
        raise not_found("Attendee")
    return attendee


async def count_sessions_of(db: AsyncSession, program_id: uuid.UUID) -> int:
    return (
        await db.scalar(
            select(func.count())
            .select_from(ClassSession)
            .where(ClassSession.program_id == program_id)
        )
        or 0
    )


async def count_bookings(db: AsyncSession, session_id: uuid.UUID) -> int:
    return (
        await db.scalar(
            select(func.count()).select_from(Booking).where(Booking.session_id == session_id)
        )
        or 0
    )


async def attendees_of(
    db: AsyncSession, booking_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[BookingAttendee]]:
    found: dict[uuid.UUID, list[BookingAttendee]] = defaultdict(list)
    if not booking_ids:
        return found
    for attendee in (
        await db.execute(
            select(BookingAttendee)
            .where(BookingAttendee.booking_id.in_(booking_ids))
            .order_by(BookingAttendee.created_at)
        )
    ).scalars():
        found[attendee.booking_id].append(attendee)
    return found


# --- Prices ---------------------------------------------------------------------


def subtotal(
    adults: int, children: int, adult_price: Decimal | None, child_price: Decimal | None
) -> Decimal | None:
    """Seats × price per seat; a child seat costs the adult price unless it
    has its own. Null while a seat has no price."""
    child_price = child_price if child_price is not None else adult_price
    if (adults and adult_price is None) or (children and child_price is None):
        return None
    return adults * (adult_price or ZERO) + children * (child_price or ZERO)


def per_seat(total: Decimal, seats: int) -> Decimal:
    """The price per seat that makes `total` — up to the next para, so the
    seats never cost less than agreed (the cents over are a discount)."""
    if seats < 1:
        raise unprocessable("There is no seat to put that total on")
    return (total / seats).quantize(CENT, rounding=ROUND_CEILING)


def apply_discount(
    obj,
    base: Decimal | None,
    given_total: Decimal | None,
    lump_sum: bool = False,
    raise_price=None,
) -> None:
    """Sets `obj.total`: `base` (the subtotal) less its discount — an amount
    or a percent. A `given_total` below the subtotal becomes the discount
    ("25 000 instead of 27 000"); above it, `raise_price(total)` raises the
    price per seat to match and returns the new subtotal. A lump sum (no
    price per seat at all) is the total as given."""
    if obj.discount_amount is not None and obj.discount_percent is not None:
        raise unprocessable("A discount is an amount or a percent, not both")
    if lump_sum:
        if given_total is not None:
            obj.total = given_total
        obj.discount_amount = obj.discount_percent = None
        return
    if base is None:
        obj.total = None
        return
    if given_total is not None:
        if given_total > base:
            if raise_price is None:
                raise unprocessable(
                    "That total is more than the seats cost "
                    f"({payments.amount_text(base, obj.currency)}) — raise the price instead"
                )
            base = raise_price(given_total)
        obj.discount_amount = base - given_total if given_total < base else None
        obj.discount_percent = None
    discount = ZERO
    if obj.discount_amount is not None:
        discount = obj.discount_amount
    elif obj.discount_percent is not None:
        discount = (base * obj.discount_percent / 100).quantize(CENT)
    obj.total = max(base - discount, ZERO)


def recompute(booking: Booking, given_total: Decimal | None = None) -> None:
    """The total follows the seats, the prices and the discount. With no price
    per seat at all, the total is a lump sum and stays as agreed. A total
    above what the seats cost raises the price of every seat to total ÷
    seats ("5 000 a person this time")."""
    no_prices = booking.adult_price is None and booking.child_price is None
    lump = no_prices and (given_total is not None or booking.total is not None)

    def raise_price(total: Decimal) -> Decimal:
        price = per_seat(total, booking.adults + booking.children)
        booking.adult_price = price
        if booking.children:
            booking.child_price = price
        return price * (booking.adults + booking.children)

    apply_discount(
        booking,
        subtotal(booking.adults, booking.children, booking.adult_price, booking.child_price),
        given_total,
        lump_sum=lump,
        raise_price=raise_price,
    )


def check_seats(booking: Booking, attendees: list[BookingAttendee]) -> None:
    """The seats hold the people named on them: the payer (when one of the
    seats) and the attendees, adults and children apart."""
    if booking.status == BookingStatus.CANCELLED:
        return
    if booking.adults + booking.children < 1:
        raise unprocessable("A booking has at least one seat — cancel it instead")
    if booking.payer_attends and booking.adults < 1:
        raise unprocessable(
            "The payer is one of the seats — add an adult seat, or say the payer does not come"
        )
    live = [a for a in attendees if a.status != BookingStatus.CANCELLED]
    adults = sum(1 for a in live if not a.child) + (1 if booking.payer_attends else 0)
    children = sum(1 for a in live if a.child)
    if adults > booking.adults:
        raise unprocessable(
            f"{plural(adults, 'adult')} named for {plural(booking.adults, 'adult seat')}"
        )
    if children > booking.children:
        raise unprocessable(
            f"{plural(children, 'child', 'children')} named for "
            f"{plural(booking.children, 'child seat')}"
        )


def people(booking: Booking, attendees: list[BookingAttendee]) -> dict[BookingStatus, int]:
    """The seats by what happened: a named attendee's own status, the
    booking's for everyone else."""
    if booking.status == BookingStatus.CANCELLED:
        return {}
    counts: dict[BookingStatus, int] = defaultdict(int)
    own = [a for a in attendees if a.status is not None and a.status != BookingStatus.CANCELLED]
    for attendee in own:
        counts[attendee.status] += 1
    counts[booking.status] += max(booking.adults + booking.children - len(own), 0)
    return counts


# --- Sessions -------------------------------------------------------------------


def check_times(starts_at: dt.datetime | None, ends_at: dt.datetime | None) -> None:
    if starts_at is None or ends_at is None:
        return
    if from_db(ends_at) <= from_db(starts_at):
        raise unprocessable("A session ends after it starts")


def check_dated(program: Program, starts_at: dt.datetime | None) -> None:
    """A course's classes are counted on dated sessions; a workshop, an event
    or a service can wait for its date."""
    if starts_at is None and program.kind == ProgramKind.COURSE:
        raise unprocessable(f"A session of {program.name} (a course) needs its date")


def effective_capacity(found: ClassSession, program: Program) -> int | None:
    return found.capacity if found.capacity is not None else program.capacity


def length_of(found: ClassSession, program: Program) -> int:
    """In minutes: end − start; while the date is to be set, the length
    planned for it, or the program's."""
    if found.starts_at is not None and found.ends_at is not None:
        return int((from_db(found.ends_at) - from_db(found.starts_at)).total_seconds() // 60)
    return found.duration_minutes or program.duration_minutes


async def session_reads(db: AsyncSession, sessions: list[ClassSession]) -> list[SessionRead]:
    """Sessions with their program, their team and their counts: people
    (seats of every booking not cancelled), attended, no-shows, bookings,
    settled, came but not settled."""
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
    bookings = list(
        (await db.execute(select(Booking).where(Booking.session_id.in_(ids)))).scalars()
    )
    attendees = await attendees_of(db, [b.id for b in bookings])
    states = await payments.booking_states(db, bookings)
    teams = await team_service.teams_of(db, ids)

    counts: dict[uuid.UUID, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for booking in bookings:
        if booking.status == BookingStatus.CANCELLED:
            continue
        bucket = counts[booking.session_id]
        by_status = people(booking, attendees.get(booking.id, []))
        bucket["taken"] += booking.adults + booking.children
        bucket["attended"] += by_status.get(BookingStatus.ATTENDED, 0)
        bucket["no_show"] += by_status.get(BookingStatus.NO_SHOW, 0)
        bucket["booking_count"] += 1
        is_settled = payments.settled(states[booking.id])
        bucket["paid"] += 1 if is_settled else 0
        if booking.status == BookingStatus.ATTENDED and not is_settled:
            bucket["unpaid"] += 1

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
                duration_minutes=length_of(found, program),
                rescheduled_from=local(found.rescheduled_from) if found.rescheduled_from else None,
                capacity=found.capacity,
                effective_capacity=effective_capacity(found, program),
                led_by=found.led_by,
                team=teams.get(found.id, []),
                note=found.note,
                status=found.status,
                **{
                    key: bucket.get(key, 0)
                    for key in ("taken", "attended", "no_show", "booking_count", "paid", "unpaid")
                },
            )
        )
    return reads


async def session_money(
    db: AsyncSession, session_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[SessionMoney]]:
    """Per session and currency: its bookings' payments net of refunds, the
    expenses spent on it, and the result."""
    if not session_ids:
        return {}
    sums: dict[uuid.UUID, dict[str, dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(Decimal))
    )
    rows = await db.execute(
        select(
            Booking.session_id, MoneyEntry.currency, MoneyEntry.kind, func.sum(MoneyEntry.amount)
        )
        .join(Booking, Booking.id == MoneyEntry.booking_id)
        .where(Booking.session_id.in_(session_ids))
        .group_by(Booking.session_id, MoneyEntry.currency, MoneyEntry.kind)
    )
    for session_id, currency, kind, total in rows:
        sign = -1 if EntryKind(kind) == EntryKind.REFUND else 1
        sums[session_id][currency]["income"] += sign * Decimal(total or 0)
    rows = await db.execute(
        select(MoneyEntry.session_id, MoneyEntry.currency, func.sum(MoneyEntry.amount))
        .where(MoneyEntry.session_id.in_(session_ids), MoneyEntry.kind == EntryKind.EXPENSE)
        .group_by(MoneyEntry.session_id, MoneyEntry.currency)
    )
    for session_id, currency, total in rows:
        sums[session_id][currency]["costs"] += Decimal(total or 0)
    return {
        sid: [
            SessionMoney(
                currency=currency,
                income=float(values["income"]),
                costs=float(values["costs"]),
                result=float(values["income"] - values["costs"]),
            )
            for currency, values in sorted(by_currency.items(), key=lambda i: i[0] != "RSD")
        ]
        for sid, by_currency in sums.items()
    }


async def session_costs(db: AsyncSession, session_id: uuid.UUID) -> list[EntryBrief]:
    rows = await db.execute(
        select(MoneyEntry)
        .where(MoneyEntry.session_id == session_id)
        .order_by(MoneyEntry.date, MoneyEntry.created_at)
    )
    return [EntryBrief.model_validate(entry) for entry in rows.scalars()]


async def session_detail(db: AsyncSession, found: ClassSession) -> SessionDetail:
    [read] = await session_reads(db, [found])
    bookings = list(
        (await db.execute(select(Booking).where(Booking.session_id == found.id))).scalars()
    )
    # By name: the roster is read down when taking attendance
    roster = sorted(await booking_reads(db, bookings), key=lambda b: b.client_name.lower())
    money = await session_money(db, [found.id])
    return SessionDetail(
        **read.model_dump(),
        bookings=roster,
        money=money.get(found.id, []),
        costs=await session_costs(db, found.id),
    )


async def capacity_warning(db: AsyncSession, found: ClassSession) -> str | None:
    """Over capacity is allowed — she decides who squeezes in — but said."""
    program = await db.get(Program, found.program_id)
    capacity = effective_capacity(found, program)
    if capacity is None:
        return None
    taken = (
        await db.scalar(
            select(func.sum(Booking.adults + Booking.children)).where(
                Booking.session_id == found.id, Booking.status != BookingStatus.CANCELLED
            )
        )
        or 0
    )
    if taken > capacity:
        return f"Over capacity: {taken} people for {plural(capacity, 'place')}"
    return None


async def set_start(db: AsyncSession, found: ClassSession, starts_at: dt.datetime | None) -> None:
    """Moving a session with people on it keeps where it was first planned;
    moving it back there forgets it. Setting the date of one still to
    schedule is not a move."""
    old = from_db(found.starts_at)
    if starts_at == old:
        return
    if old is None or starts_at is None:
        found.starts_at = starts_at
        return
    if found.rescheduled_from is not None and from_db(found.rescheduled_from) == starts_at:
        found.rescheduled_from = None
    elif found.rescheduled_from is None:
        live = await db.scalar(
            select(func.count())
            .select_from(Booking)
            .where(Booking.session_id == found.id, Booking.status != BookingStatus.CANCELLED)
        )
        if live:
            found.rescheduled_from = old
    found.starts_at = starts_at


# --- Bookings ------------------------------------------------------------------------


async def booking_reads(db: AsyncSession, bookings: list[Booking]) -> list[BookingRead]:
    if not bookings:
        return []
    ids = [b.id for b in bookings]
    attendees = await attendees_of(db, ids)
    people_ids = {b.client_id for b in bookings} | {
        a.client_id for found in attendees.values() for a in found
    }
    clients = {
        c.id: c
        for c in (await db.execute(select(Client).where(Client.id.in_(people_ids)))).scalars()
    }
    stats = await client_service.stats(db, list({b.client_id for b in bookings}))
    states = await payments.booking_states(db, bookings)
    lines = await payments.entries_for(db, "booking", ids)
    vouchers = await payments.vouchers_on(db, "booking", ids)
    moves: dict[uuid.UUID, list[BookingMove]] = defaultdict(list)
    for move in (
        await db.execute(
            select(BookingMove)
            .where(BookingMove.booking_id.in_(ids))
            .order_by(BookingMove.created_at)
        )
    ).scalars():
        moves[move.booking_id].append(move)

    reads = []
    for b in bookings:
        payer = clients[b.client_id]
        payment = states[b.id]
        income = [e for e in lines.get(b.id, []) if e.kind == EntryKind.INCOME]
        reads.append(
            BookingRead(
                id=b.id,
                session_id=b.session_id,
                client_id=b.client_id,
                client_name=payer.name,
                client_kind=payer.kind,
                client_visits=stats[b.client_id].visits,
                client_regular=stats[b.client_id].regular,
                payer_attends=b.payer_attends,
                status=b.status,
                adults=b.adults,
                children=b.children,
                seats=b.adults + b.children,
                cancelled_adults=b.cancelled_adults,
                cancelled_children=b.cancelled_children,
                adult_price=number(b.adult_price),
                child_price=number(b.child_price),
                discount_amount=number(b.discount_amount),
                discount_percent=number(b.discount_percent),
                subtotal=number(subtotal(b.adults, b.children, b.adult_price, b.child_price)),
                total=number(b.total),
                currency=b.currency,
                marked_paid=b.marked_paid,
                needs_invoice=invoice_needed(b, payer),
                payment=payment,
                paid=payments.settled(payment),
                money_entry_id=income[0].id if income else None,
                payments=[EntryBrief.model_validate(e) for e in lines.get(b.id, [])],
                vouchers=[
                    VoucherBrief(id=v.id, code=v.code, value=float(v.value), currency=v.currency)
                    for v in vouchers.get(b.id, [])
                ],
                attendees=[
                    AttendeeRead(
                        id=a.id,
                        client_id=a.client_id,
                        name=clients[a.client_id].name,
                        child=a.child,
                        status=a.status,
                        effective_status=a.status or b.status,
                    )
                    for a in attendees.get(b.id, [])
                ],
                moves=[
                    MoveRead(
                        id=m.id,
                        from_session_id=m.from_session_id,
                        to_session_id=m.to_session_id,
                        from_starts_at=local(m.from_starts_at),
                        to_starts_at=local(m.to_starts_at),
                        moved_at=m.created_at,
                        note=m.note,
                    )
                    for m in moves.get(b.id, [])
                ],
                enrollment_id=b.enrollment_id,
                is_makeup=b.is_makeup,
                note=b.note,
                created_at=b.created_at,
            )
        )
    return reads


def invoice_needed(booking: Booking, payer: Client) -> bool:
    """As set on the booking, or when the payer is a company."""
    if booking.needs_invoice is not None:
        return booking.needs_invoice
    return payer.kind == ClientKind.COMPANY


async def booking_read(db: AsyncSession, booking: Booking) -> BookingRead:
    [read] = await booking_reads(db, [booking])
    return read


async def check_free(db: AsyncSession, session_id: uuid.UUID, client: Client) -> None:
    taken = await db.scalar(
        select(Booking.id).where(Booking.session_id == session_id, Booking.client_id == client.id)
    )
    if taken:
        raise conflict(f"{client.name} is already on this session")


async def add_attendees(
    db: AsyncSession, booking: Booking, given: list[AttendeeIn]
) -> list[BookingAttendee]:
    """Names people on the booking (someone in the book, or a new profile);
    the seats must hold them."""
    existing = (await attendees_of(db, [booking.id])).get(booking.id, [])
    named = {booking.client_id} | {a.client_id for a in existing}
    added = []
    for item in given:
        client = await client_service.resolve(db, item, "someone for this seat")
        if client.id in named:
            raise conflict(f"{client.name} is already on this booking")
        named.add(client.id)
        attendee = BookingAttendee(
            booking_id=booking.id, client_id=client.id, child=item.child, status=item.status
        )
        added.append(attendee)
    check_seats(booking, [*existing, *added])
    db.add_all(added)
    await db.flush()
    return added


async def create_booking(
    db: AsyncSession, found: ClassSession, payload: BookingCreate, user_id: uuid.UUID | None
) -> tuple[Booking, MoneyEntry | None, str | None]:
    """One request for the common flow: "Jovana came with 3 friends, paid
    20 000" — the payer, the seats, the price, the names, the payment, the
    vouchers. Returns the booking, the Money line written, and a warning."""
    if found.status == SessionStatus.CANCELLED:
        raise unprocessable("This session is cancelled")
    program = await get_program(db, found.program_id)
    payer = await client_service.resolve(db, payload, "who books (and pays)")
    await check_free(db, found.id, payer)

    adults = payload.adults
    if adults is None:
        adults = 0 if payload.payer_attends is False and payload.children else 1
    payer_attends = payload.payer_attends if payload.payer_attends is not None else adults > 0

    # A total with no price per seat (in the request or the program) is the
    # agreed sum for all of it; with seat prices it is a discount on them
    seat_price = first_of(payload.adult_price, payload.child_price, program.price)
    lump_sum = payload.total is not None and seat_price is None
    booking = Booking(
        session_id=found.id,
        client_id=payer.id,
        payer_attends=payer_attends,
        status=payload.status,
        adults=adults,
        children=payload.children,
        adult_price=None if lump_sum else first_of(payload.adult_price, program.price),
        child_price=None if lump_sum else first_of(payload.child_price, program.child_price),
        discount_amount=payload.discount_amount,
        discount_percent=payload.discount_percent,
        currency=payload.currency or program.currency,
        note=payload.note,
        marked_paid=False,
        cancelled_adults=0,
        cancelled_children=0,
        is_makeup=False,
    )
    recompute(booking, payload.total)
    check_seats(booking, [])
    db.add(booking)
    await db.flush()
    await add_attendees(db, booking, payload.attendees)

    warnings = [await capacity_warning(db, found)]
    for voucher_id in payload.voucher_ids:
        voucher = await voucher_service.get_voucher(db, voucher_id)
        warnings.append(await voucher_service.redeem(db, voucher, booking=booking))

    entry = None
    if payload.payment is not None:
        target = await payments.target(db, booking_id=booking.id)
        entry = await payments.record_payment(db, target, payload.payment, user_id)
        warnings.append(await payments.overpaid(db, target))
    return booking, entry, "; ".join(w for w in warnings if w) or None


async def update_booking(db: AsyncSession, booking: Booking, updates: dict) -> None:
    """Seats, prices, discount, status, note; the total follows. A booking's
    currency stays while money hangs off it."""
    changes_currency = "currency" in updates and updates["currency"] != booking.currency
    if changes_currency and await payments.lines_of(db, "booking", booking.id):
        raise unprocessable("Money was paid in this currency — the currency stays")
    given_total = updates.pop("total", None)
    if updates.get("discount_amount") is not None:
        booking.discount_percent = None
    if updates.get("discount_percent") is not None:
        booking.discount_amount = None
    if (
        updates.get("status") == BookingStatus.CANCELLED
        and booking.status != BookingStatus.CANCELLED
    ):
        await cancel_whole(db, booking)
    for field, value in updates.items():
        setattr(booking, field, value)
    if booking.payer_attends and booking.adults == 0 and "payer_attends" not in updates:
        booking.payer_attends = False
    recompute(booking, given_total)
    attendees = (await attendees_of(db, [booking.id])).get(booking.id, [])
    check_seats(booking, attendees)
    await db.flush()


async def move_booking(
    db: AsyncSession, booking: Booking, to: ClassSession, note: str | None
) -> str | None:
    """To another session — "moved from 12 Oct to 9 Nov". The history keeps
    where it was; its money stays in the month it was paid."""
    if to.id == booking.session_id:
        raise unprocessable("That is the session it is on")
    if to.status == SessionStatus.CANCELLED:
        raise unprocessable("That session is cancelled")
    if to.starts_at is None:
        raise unprocessable("That session has no date yet — set its date first")
    if booking.status == BookingStatus.CANCELLED:
        raise unprocessable("This booking is cancelled")
    if booking.status in (BookingStatus.ATTENDED, BookingStatus.NO_SHOW):
        raise unprocessable("This booking already happened — it cannot move")
    here = await get_session(db, booking.session_id)
    if here.starts_at is None:
        raise unprocessable(
            "This booking's session has no date yet — set the date of the session instead"
        )
    program = await get_program(db, here.program_id)
    there = await get_program(db, to.program_id)
    if booking.enrollment_id is not None and there.id != program.id:
        raise unprocessable(f"A class of {program.name} moves to another {program.name} session")
    if there.kind != program.kind:
        raise unprocessable(f"A {program.kind.value} booking moves to another {program.kind.value}")
    payer = await client_service.get_client(db, booking.client_id)
    await check_free(db, to.id, payer)

    db.add(
        BookingMove(
            booking_id=booking.id,
            from_session_id=here.id,
            to_session_id=to.id,
            from_starts_at=from_db(here.starts_at),
            to_starts_at=from_db(to.starts_at),
            note=note,
        )
    )
    booking.session_id = to.id
    if booking.enrollment_id is not None:
        booking.is_makeup = True
    await db.flush()
    return await capacity_warning(db, to)


async def cancel(
    db: AsyncSession, booking: Booking, payload: BookingCancel, user_id: uuid.UUID | None
) -> MoneyEntry | None:
    """Part of a group cannot come ("7 booked, one couldn't come, we refunded
    her 4 000"): the seats go to cancelled, named attendees are marked
    cancelled, the total follows, and the refund is a line of its own. With
    nothing named — or every seat named — the whole booking is cancelled."""
    if booking.status == BookingStatus.CANCELLED:
        raise unprocessable("This booking is already cancelled")
    found = None
    if payload.refund is not None:
        # Checked before anything changes; a class of a block is refunded on the block
        found = await payments.target(db, booking_id=booking.id)
        paid = (await payments.target_state(db, found)).paid
        if float(payload.refund.amount) > paid:
            raise unprocessable(
                f"{payments.amount_text(Decimal(str(paid)), booking.currency)} was paid for "
                "this booking — at most that can go back"
            )
    attendees = (await attendees_of(db, [booking.id])).get(booking.id, [])
    by_id = {a.id: a for a in attendees}
    named = []
    for attendee_id in payload.attendee_ids:
        if attendee_id not in by_id:
            raise unprocessable("That person is not on this booking")
        named.append(by_id[attendee_id])

    adults, children = payload.adults, payload.children
    if named and not adults and not children:
        adults = sum(1 for a in named if not a.child)
        children = sum(1 for a in named if a.child)
    if adults > booking.adults or children > booking.children:
        raise unprocessable(
            f"The booking has {plural(booking.adults, 'adult seat')} and "
            f"{plural(booking.children, 'child seat')}"
        )

    if (not adults and not children) or (adults == booking.adults and children == booking.children):
        await cancel_whole(db, booking)
    else:
        booking.adults -= adults
        booking.children -= children
        booking.cancelled_adults += adults
        booking.cancelled_children += children
        for attendee in named:
            attendee.status = BookingStatus.CANCELLED
        if booking.payer_attends and booking.adults == 0:
            booking.payer_attends = False
        if booking.adult_price is not None or booking.child_price is not None:
            recompute(booking)
        check_seats(booking, attendees)
    if payload.note:
        booking.note = f"{booking.note}\n{payload.note}" if booking.note else payload.note
    await db.flush()

    if payload.refund is None:
        return None
    return await payments.record_refund(db, found, payload.refund, user_id)


async def cancel_whole(db: AsyncSession, booking: Booking) -> list[Voucher]:
    """The whole booking is off: a voucher used on it is free again (back to
    sold), to be used another time. Returns those vouchers."""
    booking.status = BookingStatus.CANCELLED
    freed = list(
        (await db.execute(select(Voucher).where(Voucher.redeemed_booking_id == booking.id)))
        .scalars()
        .all()
    )
    for voucher in freed:
        await voucher_service.unredeem(db, voucher)
    await db.flush()
    return freed


async def cancel_session(db: AsyncSession, found: ClassSession) -> str | None:
    """The session is off: every booking still `booked` on it is cancelled
    (a course class frees a make-up; a voucher used on one is free again).
    Money is never given back by itself — the bookings that hold some are
    named in the warning, to refund one by one."""
    bookings = list(
        (
            await db.execute(
                select(Booking).where(
                    Booking.session_id == found.id, Booking.status == BookingStatus.BOOKED
                )
            )
        ).scalars()
    )
    holding = []
    states = await payments.booking_states(db, [b for b in bookings if b.enrollment_id is None])
    for booking in bookings:
        await cancel_whole(db, booking)
        if booking.enrollment_id is None and states[booking.id].paid > 0:
            payer = await db.get(Client, booking.client_id)
            paid = Decimal(str(states[booking.id].paid))
            holding.append(f"{payer.name} ({payments.amount_text(paid, booking.currency)})")
    found.status = SessionStatus.CANCELLED
    await db.flush()
    if not holding:
        return None
    return (
        f"Money was paid on {plural(len(holding), 'booking')} of this session — "
        f"refund it from each if it goes back: {', '.join(holding)}"
    )


async def refund(
    db: AsyncSession, booking: Booking, payload: RefundIn, user_id: uuid.UUID | None
) -> MoneyEntry:
    return await payments.record_refund(
        db, await payments.target(db, booking_id=booking.id), payload, user_id
    )


# --- The first version's "mark paid" ---------------------------------------------------


async def pay(
    db: AsyncSession, booking: Booking, payload: BookingPay, user_id: uuid.UUID | None
) -> MoneyEntry | None:
    """Marks a booking paid — a thin alias of `POST /studio/payments`: the
    income line for what is due (or the amount given), today unless another
    day, into the cash jar unless another account. `record=False` marks it
    settled with no line."""
    if booking.status == BookingStatus.CANCELLED:
        raise unprocessable("This booking is cancelled")
    if booking.enrollment_id is not None:
        raise unprocessable("This class is paid with its course block")
    found = await payments.target(db, booking_id=booking.id)
    current = await payments.target_state(db, found)
    if payments.settled(current):
        raise conflict("Already marked paid")
    if not payload.record:
        booking.marked_paid = True
        await db.flush()
        return None
    if not payload.amount and (current.due is None or current.due <= 0):
        payer = await client_service.get_client(db, booking.client_id)
        raise unprocessable(f"Set a price for {payer.name} first — or give the amount paid")
    return await payments.record_payment(
        db,
        found,
        PaymentIn(amount=payload.amount or None, account_id=payload.account_id, date=payload.date),
        user_id,
    )


async def unpay(db: AsyncSession, booking: Booking) -> str | None:
    """Unmarks a payment: the income lines written for it go with it (the
    toggle is how a wrong tap is undone). Refused once money went back —
    a refund is history, not a wrong tap."""
    lines = (await payments.entries_for(db, "booking", [booking.id])).get(booking.id, [])
    if any(line.kind == EntryKind.REFUND for line in lines):
        raise conflict("Money was refunded on this booking — delete the lines in Money instead")
    if not lines and not booking.marked_paid:
        raise conflict("Not marked paid")
    booking.marked_paid = False
    message = None
    if len(lines) == 1:
        line = lines[0]
        message = (
            f"Its Money line ({payments.amount_text(line.amount, line.currency)}, "
            f"{line.date.day} {line.date:%b}) was deleted with it"
        )
    elif lines:
        message = f"Its {len(lines)} Money lines were deleted with it"
    for line in lines:
        await db.delete(line)
    await db.flush()
    return message


async def leaders(db: AsyncSession) -> list[str]:
    """The team, then anyone else typed in "led by" before, most used first."""
    names = [m.name for m in await team_service.members(db, include_inactive=False)] or list(
        DEFAULT_TEAM
    )
    rows = await db.execute(
        select(ClassSession.led_by, func.count())
        .where(ClassSession.led_by.is_not(None))
        .group_by(ClassSession.led_by)
        .order_by(func.count().desc())
    )
    seen = {name.lower() for name in names}
    for name, _ in rows:
        if name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


async def new_session(
    db: AsyncSession, program: Program, team_ids: list[uuid.UUID] | None = None, **fields
) -> ClassSession:
    """A session of the program: the end is the start plus the length given
    (or the program's) unless given; who ran it is the team named."""
    if program.archived:
        raise unprocessable(f"{program.name} is archived")
    starts_at = fields.pop("starts_at", None)
    ends_at = fields.pop("ends_at", None)
    duration = fields.pop("duration_minutes", None) or program.duration_minutes
    check_dated(program, starts_at)
    if starts_at is None:
        ends_at = None  # the date is to be set; its length is kept apart
        if duration != program.duration_minutes:
            fields["duration_minutes"] = duration
    else:
        starts_at = from_wire(starts_at)
        ends_at = (
            from_wire(ends_at)
            if ends_at is not None
            else starts_at + dt.timedelta(minutes=duration)
        )
    check_times(starts_at, ends_at)
    found = ClassSession(program_id=program.id, starts_at=starts_at, ends_at=ends_at, **fields)
    db.add(found)
    await db.flush()
    if team_ids:
        await team_service.set_session_team(db, found.id, team_ids)
    return found


async def update_session(db: AsyncSession, found: ClassSession, updates: dict) -> str | None:
    """A PATCH of a session (`SessionUpdate`): the program, the start (moving
    it keeps where it was first planned; null puts it back to "date to be
    set"), the end or the length, who ran it, the status (cancelling cancels
    its bookings). Returns the warning worth telling her."""
    program = await get_program(db, updates.get("program_id") or found.program_id)
    if "program_id" in updates and updates["program_id"] != found.program_id:
        if program.archived:
            raise unprocessable(f"{program.name} is archived")
        if await db.scalar(
            select(func.count())
            .select_from(Booking)
            .where(Booking.session_id == found.id, Booking.enrollment_id.is_not(None))
        ):
            raise unprocessable("Course block classes are booked on it — the program stays")

    team_ids = updates.pop("team_ids", None) if "team_ids" in updates else ...
    duration = updates.pop("duration_minutes", None)
    starts_at = from_db(found.starts_at)
    ends_at = from_db(found.ends_at)
    new_start = starts_at
    if "starts_at" in updates:
        given = updates.pop("starts_at")
        new_start = None if given is None else from_wire(given)
        if new_start is None:
            if starts_at is not None and ends_at is not None and duration is None:
                # Back to "date to be set": the length is remembered
                found.duration_minutes = int((ends_at - starts_at).total_seconds() // 60)
            ends_at = None  # back to "date to be set"
            updates.pop("ends_at", None)
        elif "ends_at" not in updates and duration is None:
            # Moved, not stretched: the end keeps the length; a first date
            # gets the length planned for it (or the program's)
            length = (
                ends_at - starts_at
                if starts_at is not None and ends_at is not None
                else dt.timedelta(minutes=found.duration_minutes or program.duration_minutes)
            )
            ends_at = new_start + length
    if "ends_at" in updates:
        given = updates.pop("ends_at")
        if new_start is None and given is not None:
            raise unprocessable("Set the start first — the date is still to be set")
        ends_at = None if given is None else from_wire(given)
    elif duration is not None:
        if new_start is None:
            found.duration_minutes = duration
        else:
            ends_at = new_start + dt.timedelta(minutes=duration)
    if new_start is not None and ends_at is None:
        raise unprocessable("A session with a start has an end")
    check_dated(program, new_start)
    check_times(new_start, ends_at)

    cancelling = (
        updates.get("status") == SessionStatus.CANCELLED and found.status != SessionStatus.CANCELLED
    )
    await set_start(db, found, new_start)
    found.ends_at = ends_at
    if new_start is not None:
        found.duration_minutes = None  # the end says it now
    for field, value in updates.items():
        setattr(found, field, value)
    if team_ids is not ...:
        await team_service.set_session_team(db, found.id, team_ids or [])
    warning = await cancel_session(db, found) if cancelling else None
    await db.flush()
    return warning


async def mark_attended(db: AsyncSession, found: ClassSession) -> int:
    """Everyone still `booked` came — named attendees too; the session is
    then done. No-shows and cancellations stay as they are. Returns how many
    bookings changed."""
    if found.status == SessionStatus.CANCELLED:
        raise unprocessable("This session is cancelled")
    if found.starts_at is None:
        raise unprocessable("This session has no date yet — set it first")
    bookings = list(
        (
            await db.execute(
                select(Booking).where(
                    Booking.session_id == found.id, Booking.status == BookingStatus.BOOKED
                )
            )
        ).scalars()
    )
    for booking in bookings:
        booking.status = BookingStatus.ATTENDED
    if bookings:
        attendees = (
            await db.execute(
                select(BookingAttendee).where(
                    BookingAttendee.booking_id.in_([b.id for b in bookings]),
                    BookingAttendee.status == BookingStatus.BOOKED,
                )
            )
        ).scalars()
        for attendee in attendees:
            attendee.status = BookingStatus.ATTENDED
    found.status = SessionStatus.DONE
    await db.flush()
    return len(bookings)
