"""
Studio — programs (what she offers), sessions (when it happens), clients
(who comes and who pays: people and companies; profiles, never accounts) and
group bookings (who booked what, for how many, at what price, and what came
in for it).

Course blocks, events, vouchers, sales and payments have routers of their
own (`courses.py`, `events.py`, `sales.py`, `payments.py`), all under
`/studio`. Reading needs a session, writing `member`. Deleting a program or a
client is `admin`, and only while nothing hangs off it (archiving is the
normal way out); a session can be deleted by a member while nobody is booked
on it (cancel it otherwise). The rules live in `app/services/`.

The database session is `db` here: "session" means a class session.
"""

import datetime as dt
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import AdminOnly, CurrentUser, MemberOnly, SessionDep, get_current_user
from app.core import clock
from app.models.sales import Voucher
from app.models.studio import (
    Booking,
    BookingAttendee,
    BookingStatus,
    ClassSession,
    Client,
    ClientKind,
    Enrollment,
    EventType,
    Program,
    ProgramKind,
)
from app.models.studio import SessionStatus as Status
from app.schemas.auth import MessageResponse
from app.schemas.studio import (
    AttendeeIn,
    AttendeeUpdate,
    BookingCancel,
    BookingCreate,
    BookingMoveIn,
    BookingPay,
    BookingResult,
    BookingUpdate,
    BulkResult,
    ClientCreate,
    ClientDetail,
    ClientRead,
    ClientUpdate,
    Overview,
    ProgramCreate,
    ProgramRead,
    ProgramUpdate,
    RefundIn,
    SeriesCreate,
    SessionCreate,
    SessionDetail,
    SessionRead,
    SessionUpdate,
)
from app.services import clients as client_service
from app.services import payments
from app.services import studio as service
from app.services import team as team_service
from app.services.money import unprocessable

router = APIRouter(
    prefix="/studio",
    tags=["studio"],
    dependencies=[Depends(get_current_user)],
)

DEFAULT_CLASSES = 4


def no_empty(updates: dict, fields: tuple[str, ...]) -> None:
    """A PATCH may leave a field out, but not blank one that must hold something."""
    for field in fields:
        if field in updates and updates[field] is None:
            raise unprocessable(f"{field.replace('_', ' ').capitalize()} cannot be empty")


def date_range(start: dt.date | None, end: dt.date | None, days: int) -> tuple[dt.date, dt.date]:
    """From today in Belgrade, `days` long, unless given; the end is included."""
    start = start or clock.today()
    end = end or start + dt.timedelta(days=days - 1)
    if end < start:
        raise unprocessable("The range ends before it starts")
    if (end - start).days > 400:
        raise unprocessable("Ask for at most a year at a time")
    return start, end


# --- Programs -------------------------------------------------------------------


async def program_reads(db: SessionDep, programs: list[Program]) -> list[ProgramRead]:
    """Each program with how much it is used: sessions (not cancelled), those
    still ahead, and when it last ran."""
    now = service.now_utc()
    rows = await db.execute(
        select(ClassSession.program_id, ClassSession.starts_at, ClassSession.status).where(
            ClassSession.program_id.in_([p.id for p in programs]),
            ClassSession.status != Status.CANCELLED,
        )
    )
    counts = {p.id: {"session_count": 0, "upcoming_count": 0} for p in programs}
    last: dict[uuid.UUID, dt.datetime] = {}
    for program_id, starts_at, session_status in rows:
        starts_at = service.from_db(starts_at)
        counts[program_id]["session_count"] += 1
        if starts_at is None:
            # The date is still to be set: ahead, wherever it lands
            if Status(session_status) == Status.PLANNED:
                counts[program_id]["upcoming_count"] += 1
            continue
        if starts_at >= now and Status(session_status) == Status.PLANNED:
            counts[program_id]["upcoming_count"] += 1
        elif starts_at < now:
            last[program_id] = max(last.get(program_id, starts_at), starts_at)
    return [
        ProgramRead.model_validate(program).model_copy(
            update={
                **counts[program.id],
                "last_session": service.local(last[program.id]) if program.id in last else None,
            }
        )
        for program in programs
    ]


def kind_defaults(program: Program) -> None:
    """An event has a type (`other` unless said); a course sells blocks (of 4
    unless said); the others have neither."""
    if program.kind == ProgramKind.EVENT:
        program.event_type = program.event_type or EventType.OTHER
    else:
        program.event_type = None
    if program.kind == ProgramKind.COURSE:
        program.classes_per_block = program.classes_per_block or DEFAULT_CLASSES
    else:
        program.classes_per_block = None


@router.get("/programs", response_model=list[ProgramRead])
async def list_programs(db: SessionDep, kind: ProgramKind | None = None) -> list[ProgramRead]:
    """Every program, archived ones included — the page decides what to show."""
    query = select(Program).order_by(Program.sort_order, Program.name)
    if kind is not None:
        query = query.where(Program.kind == kind)
    return await program_reads(db, list((await db.execute(query)).scalars()))


@router.post(
    "/programs",
    response_model=ProgramRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_program(payload: ProgramCreate, db: SessionDep) -> ProgramRead:
    fields = payload.model_dump(exclude_none=True)
    if "sort_order" not in fields:
        last = await db.scalar(select(func.max(Program.sort_order)))
        fields["sort_order"] = (last or 0) + 1
    program = Program(**fields)
    kind_defaults(program)
    db.add(program)
    await db.flush()
    [read] = await program_reads(db, [program])
    return read


@router.get("/programs/{program_id}", response_model=ProgramRead)
async def read_program(program_id: uuid.UUID, db: SessionDep) -> ProgramRead:
    [read] = await program_reads(db, [await service.get_program(db, program_id)])
    return read


@router.patch("/programs/{program_id}", response_model=ProgramRead, dependencies=[MemberOnly])
async def update_program(
    program_id: uuid.UUID, payload: ProgramUpdate, db: SessionDep
) -> ProgramRead:
    program = await service.get_program(db, program_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("name", "kind", "currency", "duration_minutes", "archived"))
    changes_kind = "kind" in updates and updates["kind"] != program.kind
    if (
        changes_kind
        and program.kind == ProgramKind.COURSE
        and await db.scalar(
            select(func.count()).select_from(Enrollment).where(Enrollment.program_id == program.id)
        )
    ):
        raise unprocessable(f"{program.name} has course blocks — it stays a course")
    for field, value in updates.items():
        setattr(program, field, value)
    kind_defaults(program)
    await db.flush()
    [read] = await program_reads(db, [program])
    return read


@router.delete("/programs/{program_id}", response_model=MessageResponse, dependencies=[AdminOnly])
async def delete_program(program_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    program = await service.get_program(db, program_id)
    used = await service.count_sessions_of(db, program_id)
    if used:
        raise service.conflict(
            f"{program.name} has {service.plural(used, 'session')} — archive it instead"
        )
    for model, column in (
        (Enrollment, Enrollment.program_id),
        (Voucher, Voucher.program_id),
    ):
        if await db.scalar(select(func.count()).select_from(model).where(column == program_id)):
            raise service.conflict(f"{program.name} is in use — archive it instead")
    await db.delete(program)
    return MessageResponse(message="Program deleted")


# --- Sessions -------------------------------------------------------------------


async def sessions_between(
    db: SessionDep,
    start: dt.date | None,
    end: dt.date | None,
    program_id: uuid.UUID | None = None,
    session_status: Status | None = None,
    kind: ProgramKind | None = None,
    scheduled: bool | None = None,
) -> list[ClassSession]:
    """Oldest first, those still to schedule last. A range only holds dated
    sessions; `scheduled` false lists only those whose date is to be set."""
    query = select(ClassSession).order_by(
        ClassSession.starts_at.is_(None), ClassSession.starts_at, ClassSession.created_at
    )
    if scheduled is True:
        query = query.where(ClassSession.starts_at.is_not(None))
    elif scheduled is False:
        query = query.where(ClassSession.starts_at.is_(None))
    if start is not None or end is not None:
        begin, finish = service.day_range(start or dt.date(2000, 1, 1), end or dt.date(2100, 1, 1))
        query = query.where(ClassSession.starts_at >= begin, ClassSession.starts_at < finish)
    if program_id is not None:
        query = query.where(ClassSession.program_id == program_id)
    if session_status is not None:
        query = query.where(ClassSession.status == session_status)
    if kind is not None:
        query = query.join(Program, Program.id == ClassSession.program_id).where(
            Program.kind == kind
        )
    return list((await db.execute(query)).scalars())


@router.get("/overview", response_model=Overview)
async def read_overview(
    db: SessionDep,
    start: dt.date | None = Query(default=None, alias="from", description="Today when left out"),
    end: dt.date | None = Query(default=None, alias="to", description="Included; a week"),
) -> Overview:
    """The agenda: the range's sessions with their fill, and what the range
    adds up to (people booked of the places there are, bookings that came but
    are not settled). Cancelled sessions are listed but not counted."""
    start, end = date_range(start, end, 7)
    reads = await service.session_reads(db, await sessions_between(db, start, end))
    live = [s for s in reads if s.status != Status.CANCELLED]
    waiting = await service.session_reads(
        db,
        [
            s
            for s in await sessions_between(db, None, None, scheduled=False)
            if s.status != Status.CANCELLED
        ],
    )
    return Overview(
        start=start,
        end=end,
        sessions=reads,
        session_count=len(live),
        taken=sum(s.taken for s in live),
        capacity=sum(s.effective_capacity or 0 for s in live),
        unpaid=sum(s.unpaid for s in live),
        to_schedule=waiting,
    )


@router.get("/sessions", response_model=list[SessionRead])
async def list_sessions(
    db: SessionDep,
    start: dt.date | None = Query(default=None, alias="from", description="Belgrade day"),
    end: dt.date | None = Query(default=None, alias="to", description="Belgrade day, included"),
    program_id: uuid.UUID | None = None,
    session_status: Status | None = Query(default=None, alias="status"),
    kind: ProgramKind | None = None,
    scheduled: bool | None = Query(
        default=None,
        description="false: only those whose date is to be set; true: only dated ones",
    ),
) -> list[SessionRead]:
    """Oldest first, those still to schedule last. Without a range, every
    session; a range holds only dated ones."""
    if start is not None and end is not None and end < start:
        raise unprocessable("The range ends before it starts")
    sessions = await sessions_between(
        db, start, end, program_id, session_status, kind, scheduled=scheduled
    )
    return await service.session_reads(db, sessions)


@router.post(
    "/sessions",
    response_model=SessionRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_session(payload: SessionCreate, db: SessionDep) -> SessionRead:
    program = await service.get_program(db, payload.program_id)
    fields = payload.model_dump(exclude_none=True, exclude={"program_id", "team_ids"})
    found = await service.new_session(db, program, team_ids=payload.team_ids, **fields)
    [read] = await service.session_reads(db, [found])
    return read


@router.post(
    "/sessions/series",
    response_model=list[SessionRead],
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_series(payload: SeriesCreate, db: SessionDep) -> list[SessionRead]:
    """A course's schedule at once: `count` sessions on the given weekdays,
    every week (or every `every_weeks`), at the first one's time."""
    program = await service.get_program(db, payload.program_id)
    common = payload.model_dump(
        exclude_none=True,
        include={"capacity", "led_by", "note", "title", "duration_minutes"},
    )
    created = [
        await service.new_session(
            db, program, team_ids=payload.team_ids, starts_at=starts_at, **common
        )
        for starts_at in service.series_starts(
            payload.starts_at, payload.count, payload.weekdays, payload.every_weeks
        )
    ]
    return await service.session_reads(db, created)


@router.get("/sessions/{session_id}", response_model=SessionDetail)
async def read_session(session_id: uuid.UUID, db: SessionDep) -> SessionDetail:
    """The session with its roster, what it earned and what was spent on it."""
    return await service.session_detail(db, await service.get_session(db, session_id))


@router.patch("/sessions/{session_id}", response_model=SessionDetail, dependencies=[MemberOnly])
async def update_session(
    session_id: uuid.UUID, payload: SessionUpdate, db: SessionDep
) -> SessionDetail:
    found = await service.get_session(db, session_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("program_id", "status"))

    program = await service.get_program(db, updates.get("program_id") or found.program_id)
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
    starts_at = service.from_db(found.starts_at)
    ends_at = service.from_db(found.ends_at)
    new_start = starts_at
    if "starts_at" in updates:
        given = updates.pop("starts_at")
        new_start = None if given is None else service.from_wire(given)
        if new_start is None:
            ends_at = None  # back to "date to be set"
            updates.pop("ends_at", None)
        elif "ends_at" not in updates:
            # Moved, not stretched: the end keeps the length; a first date
            # gets the program's length
            length = (
                ends_at - starts_at
                if starts_at is not None and ends_at is not None
                else dt.timedelta(minutes=program.duration_minutes)
            )
            ends_at = new_start + length
    if "ends_at" in updates:
        given = updates.pop("ends_at")
        if new_start is None and given is not None:
            raise unprocessable("Set the start first — the date is still to be set")
        ends_at = None if given is None else service.from_wire(given)
    if new_start is not None and ends_at is None:
        raise unprocessable("A session with a start has an end")
    service.check_dated(program, new_start)
    service.check_times(new_start, ends_at)

    cancelling = updates.get("status") == Status.CANCELLED and found.status != Status.CANCELLED
    await service.set_start(db, found, new_start)
    found.ends_at = ends_at
    for field, value in updates.items():
        setattr(found, field, value)
    if team_ids is not ...:
        await team_service.set_session_team(db, found.id, team_ids or [])
    warning = await service.cancel_session(db, found) if cancelling else None
    await db.flush()
    detail = await service.session_detail(db, found)
    detail.warning = warning
    return detail


@router.delete("/sessions/{session_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_session(session_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    found = await service.get_session(db, session_id)
    booked = await service.count_bookings(db, session_id)
    if booked:
        raise service.conflict(
            f"{service.plural(booked, 'booking')} on this session — "
            "cancel it instead, or take them off it first"
        )
    await db.delete(found)
    return MessageResponse(message="Session deleted")


@router.post(
    "/sessions/{session_id}/attended",
    response_model=BulkResult,
    dependencies=[MemberOnly],
)
async def mark_everyone_attended(session_id: uuid.UUID, db: SessionDep) -> BulkResult:
    """Everyone still `booked` came — named attendees too; the session is
    then done. No-shows and cancellations stay as they are."""
    found = await service.get_session(db, session_id)
    if found.status == Status.CANCELLED:
        raise unprocessable("This session is cancelled")
    if found.starts_at is None:
        raise unprocessable("This session has no date yet — set it first")
    bookings = list(
        (
            await db.execute(
                select(Booking).where(
                    Booking.session_id == session_id, Booking.status == BookingStatus.BOOKED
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
    found.status = Status.DONE
    await db.flush()
    return BulkResult(session=await service.session_detail(db, found), changed=len(bookings))


# --- Bookings -------------------------------------------------------------------


@router.post(
    "/sessions/{session_id}/bookings",
    response_model=BookingResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def add_booking(
    session_id: uuid.UUID, payload: BookingCreate, db: SessionDep, current_user: CurrentUser
) -> BookingResult:
    """A group order in one request: the payer (someone in the book, or a new
    profile from the name typed), the seats and prices, the people named,
    vouchers used and a payment taken. Over capacity is allowed, with a
    warning; the same payer twice on a session is not."""
    found = await service.get_session(db, session_id)
    try:
        booking, entry, warning = await service.create_booking(db, found, payload, current_user.id)
    except IntegrityError as exc:  # two taps at once
        raise service.conflict("Already on this session") from exc
    return BookingResult(
        booking=await service.booking_read(db, booking),
        warning=warning,
        message="Added to Money" if entry is not None else None,
        entry=payments.brief(entry),
    )


@router.get("/bookings/{booking_id}", response_model=BookingResult)
async def read_booking(booking_id: uuid.UUID, db: SessionDep) -> BookingResult:
    booking = await service.get_booking(db, booking_id)
    return BookingResult(booking=await service.booking_read(db, booking))


@router.patch("/bookings/{booking_id}", response_model=BookingResult, dependencies=[MemberOnly])
async def update_booking(
    booking_id: uuid.UUID, payload: BookingUpdate, db: SessionDep
) -> BookingResult:
    booking = await service.get_booking(db, booking_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("status", "currency", "adults", "children", "payer_attends"))
    await service.update_booking(db, booking, updates)
    found = await service.get_session(db, booking.session_id)
    return BookingResult(
        booking=await service.booking_read(db, booking),
        warning=await service.capacity_warning(db, found),
    )


@router.delete("/bookings/{booking_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_booking(booking_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    """Takes a booking off the roster — a mistake, not a cancellation (that
    is `/cancel`, and stays in the history). Refused while money or a voucher
    hangs off it."""
    booking = await service.get_booking(db, booking_id)
    if booking.enrollment_id is None and await payments.lines_of(db, "booking", booking.id):
        raise service.conflict("Money was paid on this booking — cancel it, or unmark paid first")
    if await db.scalar(select(Voucher.id).where(Voucher.redeemed_booking_id == booking.id)):
        raise service.conflict("A voucher was used on this booking — take it off first")
    await db.delete(booking)
    return MessageResponse(message="Removed from the session")


@router.post(
    "/bookings/{booking_id}/attendees",
    response_model=BookingResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def add_attendees(
    booking_id: uuid.UUID, payload: list[AttendeeIn], db: SessionDep
) -> BookingResult:
    """Names people on the booking; the seats must hold them."""
    booking = await service.get_booking(db, booking_id)
    await service.add_attendees(db, booking, payload)
    return BookingResult(booking=await service.booking_read(db, booking))


@router.patch("/attendees/{attendee_id}", response_model=BookingResult, dependencies=[MemberOnly])
async def update_attendee(
    attendee_id: uuid.UUID, payload: AttendeeUpdate, db: SessionDep
) -> BookingResult:
    """Child or not; their own status (`null`: the booking's) — one of a
    group did not show."""
    attendee = await service.get_attendee(db, attendee_id)
    booking = await service.get_booking(db, attendee.booking_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("child",))
    for field, value in updates.items():
        setattr(attendee, field, value)
    attendees = (await service.attendees_of(db, [booking.id])).get(booking.id, [])
    service.check_seats(booking, attendees)
    await db.flush()
    return BookingResult(booking=await service.booking_read(db, booking))


@router.delete("/attendees/{attendee_id}", response_model=BookingResult, dependencies=[MemberOnly])
async def delete_attendee(attendee_id: uuid.UUID, db: SessionDep) -> BookingResult:
    """Takes a name off the booking; the seat stays (cancel it to free it)."""
    attendee = await service.get_attendee(db, attendee_id)
    booking = await service.get_booking(db, attendee.booking_id)
    await db.delete(attendee)
    await db.flush()
    return BookingResult(booking=await service.booking_read(db, booking))


@router.post("/bookings/{booking_id}/move", response_model=BookingResult, dependencies=[MemberOnly])
async def move_booking(
    booking_id: uuid.UUID, payload: BookingMoveIn, db: SessionDep
) -> BookingResult:
    """To another session of the same kind; its history keeps where it was,
    and its money stays in the month it was paid."""
    booking = await service.get_booking(db, booking_id)
    to = await service.get_session(db, payload.session_id)
    warning = await service.move_booking(db, booking, to, payload.note)
    return BookingResult(booking=await service.booking_read(db, booking), warning=warning)


@router.post(
    "/bookings/{booking_id}/cancel", response_model=BookingResult, dependencies=[MemberOnly]
)
async def cancel_booking(
    booking_id: uuid.UUID, payload: BookingCancel, db: SessionDep, current_user: CurrentUser
) -> BookingResult:
    """Some of the group (or all of it) cannot come, with a refund if money
    goes back."""
    booking = await service.get_booking(db, booking_id)
    entry = await service.cancel(db, booking, payload, current_user.id)
    return BookingResult(
        booking=await service.booking_read(db, booking),
        message="Refund added to Money" if entry is not None else None,
        entry=payments.brief(entry),
    )


@router.post(
    "/bookings/{booking_id}/refund", response_model=BookingResult, dependencies=[MemberOnly]
)
async def refund_booking(
    booking_id: uuid.UUID, payload: RefundIn, db: SessionDep, current_user: CurrentUser
) -> BookingResult:
    """Money given back without cancelling seats (a goodwill refund)."""
    booking = await service.get_booking(db, booking_id)
    entry = await service.refund(db, booking, payload, current_user.id)
    return BookingResult(
        booking=await service.booking_read(db, booking),
        message="Refund added to Money",
        entry=payments.brief(entry),
    )


@router.post("/bookings/{booking_id}/pay", response_model=BookingResult, dependencies=[MemberOnly])
async def pay_booking(
    booking_id: uuid.UUID, payload: BookingPay, db: SessionDep, current_user: CurrentUser
) -> BookingResult:
    """The first version's "mark paid", a thin alias of `POST
    /studio/payments`: the income line for what is due, today unless
    another day (see the service)."""
    booking = await service.get_booking(db, booking_id)
    entry = await service.pay(db, booking, payload, current_user.id)
    warning = (
        await payments.overpaid(db, await payments.target(db, booking_id=booking.id))
        if entry is not None
        else None
    )
    return BookingResult(
        booking=await service.booking_read(db, booking),
        warning=warning,
        message="Added to Money" if entry is not None else None,
        entry=payments.brief(entry),
    )


@router.delete(
    "/bookings/{booking_id}/pay", response_model=BookingResult, dependencies=[MemberOnly]
)
async def unpay_booking(booking_id: uuid.UUID, db: SessionDep) -> BookingResult:
    """Unmarks it paid; the Money lines it wrote are deleted with it."""
    booking = await service.get_booking(db, booking_id)
    message = await service.unpay(db, booking)
    return BookingResult(booking=await service.booking_read(db, booking), message=message)


# --- Clients ---------------------------------------------------------------------


@router.get("/clients", response_model=list[ClientRead])
async def list_clients(
    db: SessionDep,
    q: str | None = Query(default=None, description="Name, phone, e-mail, Instagram or tag"),
    kind: ClientKind | None = None,
    sort: Literal["last_visit", "visits", "name"] = "last_visit",
    include_archived: bool = False,
    limit: int = Query(default=1000, ge=1, le=5000),
) -> list[ClientRead]:
    """With their stats. `last_visit`: most recent first, never-came last;
    `visits`: most first."""
    query = select(Client)
    if not include_archived:
        query = query.where(Client.archived.is_(False))
    if kind is not None:
        query = query.where(Client.kind == kind)
    people = [c for c in (await db.execute(query)).scalars() if client_service.matches(c, q or "")]
    stats = await client_service.stats(db, [c.id for c in people])
    reads = [ClientRead.model_validate(c).model_copy(update={"stats": stats[c.id]}) for c in people]

    reads.sort(key=lambda r: r.name.lower())
    if sort == "visits":
        reads.sort(key=lambda r: -r.stats.visits)
    elif sort == "last_visit":
        reads.sort(key=lambda r: -(r.stats.last_visit.timestamp() if r.stats.last_visit else 0))
    if q and q.strip():
        # A name that starts with what was typed beats one that merely contains it
        needle = q.strip().lower()
        reads.sort(key=lambda r: not r.name.lower().startswith(needle))
    return reads[:limit]


@router.post(
    "/clients",
    response_model=ClientRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_client(payload: ClientCreate, db: SessionDep) -> ClientRead:
    fields = payload.model_dump(exclude_none=True)
    fields.setdefault("tags", [])
    fields.setdefault("kind", ClientKind.PERSON)
    client = Client(**fields)
    db.add(client)
    await db.flush()
    await db.refresh(client)
    return ClientRead.model_validate(client)


@router.get("/clients/{client_id}", response_model=ClientDetail)
async def read_client(client_id: uuid.UUID, db: SessionDep) -> ClientDetail:
    """The profile, the stats, every booking (as the payer or named on it),
    newest first, the payments and the vouchers."""
    client = await client_service.get_client(db, client_id)
    stats = await client_service.stats(db, [client.id])
    return ClientDetail.model_validate(client).model_copy(
        update={
            "stats": stats[client.id],
            "history": await client_service.history(db, client.id),
            "payments": await client_service.payment_lines(db, client.id),
            "vouchers": await client_service.vouchers_of(db, client.id),
        }
    )


@router.patch("/clients/{client_id}", response_model=ClientDetail, dependencies=[MemberOnly])
async def update_client(
    client_id: uuid.UUID, payload: ClientUpdate, db: SessionDep
) -> ClientDetail:
    client = await client_service.get_client(db, client_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("name", "kind", "archived"))
    if "tags" in updates and updates["tags"] is None:
        updates["tags"] = []
    for field, value in updates.items():
        setattr(client, field, value)
    await db.flush()
    await db.refresh(client)
    return await read_client(client_id, db)


@router.delete("/clients/{client_id}", response_model=MessageResponse, dependencies=[AdminOnly])
async def delete_client(client_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    client = await client_service.get_client(db, client_id)
    used = await client_service.uses_of(db, client_id)
    if used:
        raise service.conflict(
            f"{client.name} has bookings, payments or vouchers — archive them instead"
        )
    await db.delete(client)
    return MessageResponse(message="Client deleted")


# --- Helpers --------------------------------------------------------------------


@router.get("/leaders", response_model=list[str])
async def list_leaders(db: SessionDep) -> list[str]:
    """Names for the free-text "Led by": the team, then anyone typed before."""
    return await service.leaders(db)


@router.get("/tags", response_model=list[str])
async def list_tags(db: SessionDep) -> list[str]:
    """Every client tag in use, most used first."""
    counts: dict[str, int] = {}
    for tags in (await db.execute(select(Client.tags))).scalars():
        for tag in tags or []:
            counts[tag] = counts.get(tag, 0) + 1
    return sorted(counts, key=lambda tag: (-counts[tag], tag))
