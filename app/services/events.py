"""
Events — a team building or a birthday party: a session of an event program,
booked by one payer (a company or a person: whoever orders it) for a number
of people at a price (per person, or one sum). Advances are normal — paid
weeks before, the rest later or never — so they are simply its payments, and
"the advance was all" is the booking settled. An advance can be spent on the
event's materials before it happens: those expenses point at the session,
and the event shows what it earned (paid − costs).

The people coming are the booking's attendees: each one a client profile
(made from the name when new), so they show in People with the event in
their history. Naming more people than there are seats grows the seats —
with a price per person the total follows, a lump sum stays.

Nothing here is a structure of its own: an event is a session + a booking +
Money lines, so the agenda, People and Money read it like any other.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.money import EntryKind, MoneyEntry
from app.models.studio import (
    Booking,
    BookingAttendee,
    BookingStatus,
    ClassSession,
    ClientKind,
    EventType,
    Program,
    ProgramKind,
    SessionStatus,
)
from app.schemas.studio import (
    AttendeeIn,
    BookingCreate,
    ClientRef,
    EntryBrief,
    EventCreate,
    EventRead,
    EventUpdate,
)
from app.services import clients as client_service
from app.services import payments
from app.services import studio as studio_service
from app.services.money import unprocessable

# The program an event of a type lands on when she has not made one: name,
# length in minutes, colour. Made on first use, renamed freely after.
EVENT_PROGRAMS = {
    EventType.TEAM_BUILDING: ("Team building", 180, "indigo"),
    EventType.BIRTHDAY: ("Birthday party", 120, "pink"),
    EventType.OTHER: ("Event", 120, "violet"),
}

ORDERER_FIELDS = ("client_id", "name", "phone", "email", "instagram", "kind", "channel")
SESSION_FIELDS = ("title", "starts_at", "duration_minutes", "team_ids", "note")
BOOKING_FIELDS = ("adults", "children", "payer_attends", "adult_price", "child_price", "total")


async def event_program(
    db: AsyncSession, program_id: uuid.UUID | None, event_type: EventType | None
) -> Program:
    """The program named — it must be an event — or the first event
    program of that type (made when there is none yet: she should not have
    to set up a program before her first team building)."""
    if program_id is not None:
        program = await studio_service.get_program(db, program_id)
        if program.kind != ProgramKind.EVENT:
            raise unprocessable(f"{program.name} is not an event")
        return program
    event_type = event_type or EventType.OTHER
    program = await db.scalar(
        select(Program)
        .where(
            Program.kind == ProgramKind.EVENT,
            Program.event_type == event_type,
            Program.archived.is_(False),
        )
        .order_by(Program.sort_order, Program.name)
        .limit(1)
    )
    if program is not None:
        return program
    name, minutes, color = EVENT_PROGRAMS[event_type]
    last = await db.scalar(select(func.max(Program.sort_order)))
    program = Program(
        name=name,
        kind=ProgramKind.EVENT,
        event_type=event_type,
        duration_minutes=minutes,
        color=color,
        currency="RSD",
        archived=False,
        sort_order=(last or 0) + 1,
    )
    db.add(program)
    await db.flush()
    return program


def named(attendees: list[AttendeeIn] | list[BookingAttendee]) -> tuple[int, int]:
    """Adults and children among the people named (cancelled ones aside)."""
    live = [a for a in attendees if a.status != BookingStatus.CANCELLED]
    return sum(1 for a in live if not a.child), sum(1 for a in live if a.child)


async def create(
    db: AsyncSession, payload: EventCreate, user_id: uuid.UUID | None
) -> tuple[ClassSession, MoneyEntry | None, str | None]:
    program = await event_program(db, payload.program_id, payload.event_type)
    payer = await client_service.resolve(db, payload, "who orders it")
    found = await studio_service.new_session(
        db,
        program,
        team_ids=payload.team_ids,
        **payload.model_dump(
            exclude_none=True, include={"starts_at", "ends_at", "duration_minutes", "title", "note"}
        ),
    )

    # A company orders for its people; it is not one of them unless said
    attends = payload.payer_attends
    if attends is None and payer.kind == ClientKind.COMPANY:
        attends = False
    named_adults, named_children = named(payload.attendees)
    children = max(payload.children, named_children)
    adults = payload.adults
    if adults is None:
        adults = 0 if attends is False and (children or named_adults) else 1
    if attends is None:
        attends = adults > 0
    adults = max(adults, named_adults + (1 if attends else 0))

    advance = payload.advance
    if advance is not None and advance.needs_invoice is None:
        advance = advance.model_copy(update={"needs_invoice": payload.needs_invoice})
    booking, entry, warning = await studio_service.create_booking(
        db,
        found,
        BookingCreate(
            client_id=payer.id,
            payer_attends=attends,
            adults=adults,
            children=children,
            adult_price=payload.adult_price,
            child_price=payload.child_price,
            currency=payload.currency,
            discount_amount=payload.discount_amount,
            discount_percent=payload.discount_percent,
            total=payload.total,
            attendees=payload.attendees,
            payment=advance,
        ),
        user_id,
    )
    booking.needs_invoice = payload.needs_invoice
    await db.flush()
    return found, entry, warning


async def main_booking(db: AsyncSession, found: ClassSession) -> Booking | None:
    """Whoever ordered it: the first booking not cancelled (or the first)."""
    bookings = list(
        (
            await db.execute(
                select(Booking).where(Booking.session_id == found.id).order_by(Booking.created_at)
            )
        ).scalars()
    )
    live = [b for b in bookings if b.status != BookingStatus.CANCELLED]
    return (live or bookings or [None])[0]


async def get_event(db: AsyncSession, session_id: uuid.UUID) -> ClassSession:
    found = await studio_service.get_session(db, session_id)
    program = await studio_service.get_program(db, found.program_id)
    if program.kind != ProgramKind.EVENT:
        raise unprocessable(f"{program.name} is not an event")
    return found


async def change_orderer(
    db: AsyncSession, found: ClassSession, booking: Booking, ref: ClientRef
) -> None:
    """Someone else orders it (a wrong pick): the booking and its payment
    lines move to them. Named among the people already, they stop being
    one of the names — they are the orderer now."""
    payer = await client_service.resolve(db, ref, "who orders it")
    if payer.id == booking.client_id:
        return
    await studio_service.check_free(db, found.id, payer)
    for attendee in (await studio_service.attendees_of(db, [booking.id])).get(booking.id, []):
        if attendee.client_id == payer.id:
            await db.delete(attendee)
    lines = (
        await db.execute(
            select(MoneyEntry).where(
                MoneyEntry.booking_id == booking.id, MoneyEntry.client_id == booking.client_id
            )
        )
    ).scalars()
    for line in lines:
        line.client_id = payer.id
        line.counterparty = payer.name
    booking.client_id = payer.id
    await db.flush()


async def set_status(db: AsyncSession, found: ClassSession, wanted: SessionStatus) -> str | None:
    """Done: everyone came (it needs its date). Cancelled: the booking is
    off and the money on it is named in the warning — an advance kept is
    still income. Planned: open again, the booking with it."""
    if wanted == found.status:
        return None
    if wanted == SessionStatus.DONE:
        if found.status == SessionStatus.CANCELLED:
            await set_status(db, found, SessionStatus.PLANNED)
        await studio_service.mark_attended(db, found)
        return None
    if wanted == SessionStatus.CANCELLED:
        if found.status == SessionStatus.DONE:
            await set_status(db, found, SessionStatus.PLANNED)
        return await studio_service.update_session(db, found, {"status": SessionStatus.CANCELLED})
    # Planned again
    bookings = list(
        (await db.execute(select(Booking).where(Booking.session_id == found.id))).scalars()
    )
    was = found.status
    # What closing it changed goes back: cancelled → booked, came → booked
    undo = BookingStatus.CANCELLED if was == SessionStatus.CANCELLED else BookingStatus.ATTENDED
    for booking in bookings:
        if booking.status == undo:
            booking.status = BookingStatus.BOOKED
    if was == SessionStatus.DONE and bookings:
        attendees = (
            await db.execute(
                select(BookingAttendee).where(
                    BookingAttendee.booking_id.in_([b.id for b in bookings]),
                    BookingAttendee.status == BookingStatus.ATTENDED,
                )
            )
        ).scalars()
        for attendee in attendees:
            attendee.status = BookingStatus.BOOKED
    found.status = SessionStatus.PLANNED
    await db.flush()
    return None


async def update(
    db: AsyncSession, found: ClassSession, payload: EventUpdate, user_id: uuid.UUID | None
) -> str | None:
    """One edit for the whole event (`EventUpdate`). Returns the warning."""
    updates = payload.model_dump(exclude_unset=True)
    warnings: list[str | None] = []

    session_updates = {k: updates.pop(k) for k in SESSION_FIELDS if k in updates}
    event_type = updates.pop("event_type", None)
    program_id = updates.pop("program_id", None)
    if event_type is not None or program_id is not None:
        session_updates["program_id"] = (await event_program(db, program_id, event_type)).id
    if session_updates:
        warnings.append(await studio_service.update_session(db, found, session_updates))

    ref = {k: updates.pop(k) for k in ORDERER_FIELDS if k in updates}
    booking_updates = {k: updates.pop(k) for k in BOOKING_FIELDS if k in updates}
    booking = await main_booking(db, found)
    # Its income lines follow a change of "needs invoice" (set, or by who
    # orders it) — not every edit: the edit sheet always sends it, and a line
    # she set apart in Money keeps its own
    invoice_before = (
        studio_service.invoice_needed(
            booking, await client_service.get_client(db, booking.client_id)
        )
        if booking is not None
        else None
    )
    if ref.get("client_id") or ref.get("name"):
        if booking is None:
            # An event made as a bare session: whoever orders it now books it
            booking, _, warning = await studio_service.create_booking(
                db, found, BookingCreate(**ref, **booking_updates), user_id
            )
            warnings.append(warning)
            booking_updates = {}
        else:
            await change_orderer(db, found, booking, ClientRef(**ref))

    if booking is None and (booking_updates or {"needs_invoice", "settled"} & updates.keys()):
        raise unprocessable("Say who orders it first")
    if booking_updates:
        clear_price = (
            "total" in booking_updates
            and booking_updates["total"] is None
            and booking_updates.get("adult_price", booking.adult_price) is None
            and booking_updates.get("child_price", booking.child_price) is None
        )
        await studio_service.update_booking(db, booking, booking_updates)
        if clear_price:
            booking.total = None
            booking.discount_amount = booking.discount_percent = None
    if "needs_invoice" in updates:
        booking.needs_invoice = updates.pop("needs_invoice")
    if invoice_before is not None:
        payer = await client_service.get_client(db, booking.client_id)
        needed = studio_service.invoice_needed(booking, payer)
        if needed != invoice_before:
            for line in (
                await db.execute(
                    select(MoneyEntry).where(
                        MoneyEntry.booking_id == booking.id, MoneyEntry.kind == EntryKind.INCOME
                    )
                )
            ).scalars():
                line.needs_invoice = needed
    if "settled" in updates:
        booking.marked_paid = bool(updates.pop("settled"))

    if updates.get("status") is not None:
        warnings.append(await set_status(db, found, updates.pop("status")))
    await db.flush()
    return "; ".join(w for w in warnings if w) or None


async def add_participants(
    db: AsyncSession, found: ClassSession, given: list[AttendeeIn]
) -> str | None:
    """Names people on the event; more people than seats grows the seats
    (the total follows a price per person; a lump sum stays). Returns what
    changed, worth saying."""
    booking = await main_booking(db, found)
    if booking is None:
        raise unprocessable("Say who orders it first")
    if booking.status == BookingStatus.CANCELLED:
        raise unprocessable("This event is cancelled")
    existing = (await studio_service.attendees_of(db, [booking.id])).get(booking.id, [])
    adults_now, children_now = named(existing)
    adults_new, children_new = named(given)
    need_adults = adults_now + adults_new + (1 if booking.payer_attends else 0)
    need_children = children_now + children_new
    seats_before = booking.adults + booking.children
    total_before = booking.total
    booking.adults = max(booking.adults, need_adults)
    booking.children = max(booking.children, need_children)
    seats = booking.adults + booking.children
    if seats != seats_before:
        studio_service.recompute(booking)
    await studio_service.add_attendees(db, booking, given)
    if seats == seats_before:
        return None
    said = f"{seats} people now (was {seats_before})"
    if booking.total is not None and booking.total != total_before:
        said += f" — the total is {payments.amount_text(booking.total, booking.currency)}"
    return said


async def delete(db: AsyncSession, found: ClassSession) -> None:
    """Only while no money hangs off it (no payment, no cost) — cancel it
    otherwise. The profiles made for it stay in People."""
    bookings = list(
        (await db.execute(select(Booking).where(Booking.session_id == found.id))).scalars()
    )
    hanging = MoneyEntry.session_id == found.id
    if bookings:
        hanging = hanging | MoneyEntry.booking_id.in_([b.id for b in bookings])
    if await db.scalar(select(func.count()).select_from(MoneyEntry).where(hanging)):
        raise studio_service.conflict(
            "Money hangs off this event — cancel it instead, or delete its lines in Money first"
        )
    for booking in bookings:
        await studio_service.cancel_whole(db, booking)  # frees a voucher used on it
        await db.delete(booking)
    await db.flush()
    await db.delete(found)
    await db.flush()


async def event_reads(db: AsyncSession, sessions: list[ClassSession]) -> list[EventRead]:
    if not sessions:
        return []
    reads = await studio_service.session_reads(db, sessions)
    money = await studio_service.session_money(db, [s.id for s in sessions])
    programs = {
        p.id: p
        for p in (
            await db.execute(
                select(Program).where(Program.id.in_({s.program_id for s in sessions}))
            )
        ).scalars()
    }
    events = []
    for found, read in zip(sessions, reads, strict=True):
        bookings = list(
            (
                await db.execute(
                    select(Booking)
                    .where(Booking.session_id == found.id)
                    .order_by(Booking.created_at)
                )
            ).scalars()
        )
        live = [b for b in bookings if b.status != BookingStatus.CANCELLED] or bookings
        main = live[0] if live else None
        booking_read = await studio_service.booking_read(db, main) if main else None
        advances = (
            list(
                (
                    await db.execute(
                        select(MoneyEntry)
                        .where(
                            MoneyEntry.booking_id.in_([b.id for b in bookings]),
                            MoneyEntry.kind.in_([EntryKind.INCOME, EntryKind.REFUND]),
                        )
                        .order_by(MoneyEntry.date, MoneyEntry.created_at)
                    )
                ).scalars()
            )
            if bookings
            else []
        )
        events.append(
            EventRead(
                session=read,
                booking=booking_read,
                event_type=programs[found.program_id].event_type,
                agreed=booking_read.total if booking_read else None,
                payment=booking_read.payment if booking_read else None,
                advances=[EntryBrief.model_validate(e) for e in advances],
                costs=await studio_service.session_costs(db, found.id),
                money=money.get(found.id, []),
            )
        )
    return events


async def event_read(db: AsyncSession, found: ClassSession) -> EventRead:
    [read] = await event_reads(db, [found])
    return read
