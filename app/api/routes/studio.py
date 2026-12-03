"""
Studio — programs (what she offers), sessions (when it happens), participants
(who comes; profiles, never accounts) and bookings (who came to what, and
whether they paid).

Shaped like the Money router. Reading needs a session, writing `member`.
Deleting a program or a participant is `admin`, and only while nothing hangs
off it (archiving is the normal way out); a session can be deleted by a
member while nobody is booked on it (cancel it otherwise). The rules and the
counts live in `app/services/studio.py`.

The database session is `db` here: "session" means a class session.
"""

import datetime as dt
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import AdminOnly, CurrentUser, MemberOnly, SessionDep, get_current_user
from app.core import clock
from app.models.studio import Booking, BookingStatus, ClassSession, Participant, Program
from app.models.studio import SessionStatus as Status
from app.schemas.auth import MessageResponse
from app.schemas.studio import (
    BookingCreate,
    BookingPay,
    BookingResult,
    BookingUpdate,
    BulkResult,
    Overview,
    ParticipantCreate,
    ParticipantDetail,
    ParticipantRead,
    ParticipantUpdate,
    ProgramCreate,
    ProgramRead,
    ProgramUpdate,
    SeriesCreate,
    SessionCreate,
    SessionDetail,
    SessionRead,
    SessionUpdate,
)
from app.services import studio as service
from app.services.money import unprocessable

router = APIRouter(
    prefix="/studio",
    tags=["studio"],
    dependencies=[Depends(get_current_user)],
)


def _no_empty(updates: dict, fields: tuple[str, ...]) -> None:
    """A PATCH may leave a field out, but not blank one that must hold something."""
    for field in fields:
        if field in updates and updates[field] is None:
            raise unprocessable(f"{field.replace('_', ' ').capitalize()} cannot be empty")


def _range(start: dt.date | None, end: dt.date | None, days: int) -> tuple[dt.date, dt.date]:
    """From today in Belgrade, `days` long, unless given; the end is included."""
    start = start or clock.today()
    end = end or start + dt.timedelta(days=days - 1)
    if end < start:
        raise unprocessable("The range ends before it starts")
    if (end - start).days > 400:
        raise unprocessable("Ask for at most a year at a time")
    return start, end


# --- Programs -------------------------------------------------------------------


async def _program_reads(db: SessionDep, programs: list[Program]) -> list[ProgramRead]:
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


@router.get("/programs", response_model=list[ProgramRead])
async def list_programs(db: SessionDep) -> list[ProgramRead]:
    """Every program, archived ones included — the page decides what to show."""
    result = await db.execute(select(Program).order_by(Program.sort_order, Program.name))
    return await _program_reads(db, list(result.scalars()))


@router.post(
    "/programs",
    response_model=ProgramRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_program(payload: ProgramCreate, db: SessionDep) -> ProgramRead:
    fields = payload.model_dump(exclude_none=True)
    if "sort_order" not in fields:
        last = await db.scalar(
            select(Program.sort_order).order_by(Program.sort_order.desc()).limit(1)
        )
        fields["sort_order"] = (last or 0) + 1
    program = Program(**fields)
    db.add(program)
    await db.flush()
    [read] = await _program_reads(db, [program])
    return read


@router.get("/programs/{program_id}", response_model=ProgramRead)
async def read_program(program_id: uuid.UUID, db: SessionDep) -> ProgramRead:
    [read] = await _program_reads(db, [await service.get_program(db, program_id)])
    return read


@router.patch("/programs/{program_id}", response_model=ProgramRead, dependencies=[MemberOnly])
async def update_program(
    program_id: uuid.UUID, payload: ProgramUpdate, db: SessionDep
) -> ProgramRead:
    program = await service.get_program(db, program_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(updates, ("name", "kind", "currency", "duration_minutes", "archived"))
    for field, value in updates.items():
        setattr(program, field, value)
    await db.flush()
    [read] = await _program_reads(db, [program])
    return read


@router.delete("/programs/{program_id}", response_model=MessageResponse, dependencies=[AdminOnly])
async def delete_program(program_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    program = await service.get_program(db, program_id)
    used = await service.count_sessions_of(db, program_id)
    if used:
        raise service.conflict(
            f"{program.name} has {service.plural(used, 'session')} — archive it instead"
        )
    await db.delete(program)
    return MessageResponse(message="Program deleted")


# --- Sessions -------------------------------------------------------------------


async def _sessions_between(
    db: SessionDep,
    start: dt.date | None,
    end: dt.date | None,
    program_id: uuid.UUID | None = None,
    session_status: Status | None = None,
) -> list[ClassSession]:
    query = select(ClassSession).order_by(ClassSession.starts_at, ClassSession.id)
    if start is not None or end is not None:
        begin, finish = service.day_range(start or dt.date(2000, 1, 1), end or dt.date(2100, 1, 1))
        query = query.where(ClassSession.starts_at >= begin, ClassSession.starts_at < finish)
    if program_id is not None:
        query = query.where(ClassSession.program_id == program_id)
    if session_status is not None:
        query = query.where(ClassSession.status == session_status)
    return list((await db.execute(query)).scalars())


@router.get("/overview", response_model=Overview)
async def read_overview(
    db: SessionDep,
    start: dt.date | None = Query(default=None, alias="from", description="Today when left out"),
    end: dt.date | None = Query(default=None, alias="to", description="Included; a week"),
) -> Overview:
    """The agenda: the range's sessions with their fill, and what the range
    adds up to (places taken of the places there are, attended but unpaid).
    Cancelled sessions are listed but not counted."""
    start, end = _range(start, end, 7)
    reads = await service.session_reads(db, await _sessions_between(db, start, end))
    live = [s for s in reads if s.status != Status.CANCELLED]
    return Overview(
        start=start,
        end=end,
        sessions=reads,
        session_count=len(live),
        taken=sum(s.taken for s in live),
        capacity=sum(s.effective_capacity or 0 for s in live),
        unpaid=sum(s.unpaid for s in live),
    )


@router.get("/sessions", response_model=list[SessionRead])
async def list_sessions(
    db: SessionDep,
    start: dt.date | None = Query(default=None, alias="from", description="Belgrade day"),
    end: dt.date | None = Query(default=None, alias="to", description="Belgrade day, included"),
    program_id: uuid.UUID | None = None,
    session_status: Status | None = Query(default=None, alias="status"),
) -> list[SessionRead]:
    """Oldest first. Without a range, every session."""
    if start is not None and end is not None and end < start:
        raise unprocessable("The range ends before it starts")
    sessions = await _sessions_between(db, start, end, program_id, session_status)
    return await service.session_reads(db, sessions)


async def _new_session(db: SessionDep, program: Program, **fields) -> ClassSession:
    if program.archived:
        raise unprocessable(f"{program.name} is archived")
    starts_at = service.from_wire(fields.pop("starts_at"))
    ends_at = fields.pop("ends_at", None)
    duration = fields.pop("duration_minutes", None) or program.duration_minutes
    ends_at = (
        service.from_wire(ends_at)
        if ends_at is not None
        else starts_at + dt.timedelta(minutes=duration)
    )
    service.check_times(starts_at, ends_at)
    found = ClassSession(program_id=program.id, starts_at=starts_at, ends_at=ends_at, **fields)
    db.add(found)
    return found


@router.post(
    "/sessions",
    response_model=SessionRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_session(payload: SessionCreate, db: SessionDep) -> SessionRead:
    program = await service.get_program(db, payload.program_id)
    fields = payload.model_dump(exclude_none=True, exclude={"program_id"})
    found = await _new_session(db, program, **fields)
    await db.flush()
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
        await _new_session(db, program, starts_at=starts_at, **common)
        for starts_at in service.series_starts(
            payload.starts_at, payload.count, payload.weekdays, payload.every_weeks
        )
    ]
    await db.flush()
    return await service.session_reads(db, created)


@router.get("/sessions/{session_id}", response_model=SessionDetail)
async def read_session(session_id: uuid.UUID, db: SessionDep) -> SessionDetail:
    """The session with its roster."""
    return await service.session_detail(db, await service.get_session(db, session_id))


@router.patch("/sessions/{session_id}", response_model=SessionDetail, dependencies=[MemberOnly])
async def update_session(
    session_id: uuid.UUID, payload: SessionUpdate, db: SessionDep
) -> SessionDetail:
    found = await service.get_session(db, session_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(updates, ("program_id", "starts_at", "ends_at", "status"))

    if "program_id" in updates and updates["program_id"] != found.program_id:
        program = await service.get_program(db, updates["program_id"])
        if program.archived:
            raise unprocessable(f"{program.name} is archived")

    starts_at = service.from_db(found.starts_at)
    ends_at = service.from_db(found.ends_at)
    if "starts_at" in updates:
        new_start = service.from_wire(updates.pop("starts_at"))
        if "ends_at" not in updates:
            # Moved, not stretched: the end keeps the length
            ends_at = new_start + (ends_at - starts_at)
        starts_at = new_start
    if "ends_at" in updates:
        ends_at = service.from_wire(updates.pop("ends_at"))
    service.check_times(starts_at, ends_at)

    found.starts_at, found.ends_at = starts_at, ends_at
    for field, value in updates.items():
        setattr(found, field, value)
    await db.flush()
    return await service.session_detail(db, found)


@router.delete("/sessions/{session_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_session(session_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    found = await service.get_session(db, session_id)
    booked = await service.count_bookings(db, session_id=session_id)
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
    """Everyone still `booked` came; the session is then done. No-shows and
    cancellations stay as they are."""
    found = await service.get_session(db, session_id)
    if found.status == Status.CANCELLED:
        raise unprocessable("This session is cancelled")
    bookings = (
        await db.execute(
            select(Booking).where(
                Booking.session_id == session_id, Booking.status == BookingStatus.BOOKED
            )
        )
    ).scalars()
    changed = 0
    for booking in bookings:
        booking.status = BookingStatus.ATTENDED
        changed += 1
    found.status = Status.DONE
    await db.flush()
    return BulkResult(session=await service.session_detail(db, found), changed=changed)


# --- Bookings -------------------------------------------------------------------


@router.post(
    "/sessions/{session_id}/bookings",
    response_model=BookingResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def add_booking(
    session_id: uuid.UUID, payload: BookingCreate, db: SessionDep
) -> BookingResult:
    """Puts someone on the session: a participant already in the book, or a
    new one made from the name typed. Over capacity is allowed, with a
    warning; the same person twice is not."""
    found = await service.get_session(db, session_id)
    if found.status == Status.CANCELLED:
        raise unprocessable("This session is cancelled")
    program = await service.get_program(db, found.program_id)

    if payload.participant_id is not None:
        participant = await service.get_participant(db, payload.participant_id)
        taken = await db.scalar(
            select(Booking.id).where(
                Booking.session_id == session_id, Booking.participant_id == participant.id
            )
        )
        if taken:
            raise service.conflict(f"{participant.name} is already on this session")
    elif payload.name:
        participant = Participant(name=payload.name, phone=payload.phone, tags=[])
        db.add(participant)
        await db.flush()
    else:
        raise unprocessable("Pick someone, or type the name of someone new")

    booking = Booking(
        session_id=session_id,
        participant_id=participant.id,
        status=payload.status,
        price=payload.price if payload.price is not None else program.price,
        currency=payload.currency or program.currency,
        note=payload.note,
    )
    db.add(booking)
    try:
        await db.flush()
    except IntegrityError as exc:  # two taps at once
        raise service.conflict(f"{participant.name} is already on this session") from exc
    return BookingResult(
        booking=await service.booking_read(db, booking),
        warning=await service.capacity_warning(db, found),
    )


@router.patch("/bookings/{booking_id}", response_model=BookingResult, dependencies=[MemberOnly])
async def update_booking(
    booking_id: uuid.UUID, payload: BookingUpdate, db: SessionDep
) -> BookingResult:
    booking = await service.get_booking(db, booking_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(updates, ("status", "currency"))
    changes_price = (
        updates.get("price", booking.price) != booking.price
        or updates.get("currency", booking.currency) != booking.currency
    )
    if booking.paid and booking.money_entry_id is not None and changes_price:
        raise unprocessable("Already paid — unmark paid to change the price")
    for field, value in updates.items():
        setattr(booking, field, value)
    await db.flush()
    found = await service.get_session(db, booking.session_id)
    return BookingResult(
        booking=await service.booking_read(db, booking),
        warning=await service.capacity_warning(db, found) if "status" in updates else None,
    )


@router.delete("/bookings/{booking_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_booking(booking_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    """Takes someone off the roster — a mistake, not a cancellation (that is a
    status, and stays in their history)."""
    booking = await service.get_booking(db, booking_id)
    if booking.paid and booking.money_entry_id is not None:
        raise service.conflict("Paid, with a line in Money — unmark paid first")
    await db.delete(booking)
    return MessageResponse(message="Removed from the session")


@router.post("/bookings/{booking_id}/pay", response_model=BookingResult, dependencies=[MemberOnly])
async def pay_booking(
    booking_id: uuid.UUID, payload: BookingPay, db: SessionDep, current_user: CurrentUser
) -> BookingResult:
    """Marks it paid and writes the income line in Money (see the service)."""
    booking = await service.get_booking(db, booking_id)
    entry = await service.pay(db, booking, payload, current_user)
    return BookingResult(
        booking=await service.booking_read(db, booking),
        message="Added to Money" if entry is not None else None,
    )


@router.delete(
    "/bookings/{booking_id}/pay", response_model=BookingResult, dependencies=[MemberOnly]
)
async def unpay_booking(booking_id: uuid.UUID, db: SessionDep) -> BookingResult:
    """Unmarks it paid; the Money line it wrote is deleted with it."""
    booking = await service.get_booking(db, booking_id)
    message = await service.unpay(db, booking)
    return BookingResult(booking=await service.booking_read(db, booking), message=message)


# --- Participants ---------------------------------------------------------------


@router.get("/participants", response_model=list[ParticipantRead])
async def list_participants(
    db: SessionDep,
    q: str | None = Query(default=None, description="Name, phone, e-mail, Instagram or tag"),
    sort: Literal["last_visit", "visits", "name"] = "last_visit",
    include_archived: bool = False,
    limit: int = Query(default=1000, ge=1, le=5000),
) -> list[ParticipantRead]:
    """With their stats. `last_visit`: most recent first, never-came last;
    `visits`: most first."""
    query = select(Participant)
    if not include_archived:
        query = query.where(Participant.archived.is_(False))
    people = [p for p in (await db.execute(query)).scalars() if service.matches(p, q or "")]
    stats = await service.participant_stats(db, [p.id for p in people])
    reads = [
        ParticipantRead.model_validate(p).model_copy(update={"stats": stats[p.id]}) for p in people
    ]

    def by_name(read: ParticipantRead) -> str:
        return read.name.lower()

    reads.sort(key=by_name)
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
    "/participants",
    response_model=ParticipantRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_participant(payload: ParticipantCreate, db: SessionDep) -> ParticipantRead:
    fields = payload.model_dump(exclude_none=True)
    fields.setdefault("tags", [])
    participant = Participant(**fields)
    db.add(participant)
    await db.flush()
    await db.refresh(participant)
    return ParticipantRead.model_validate(participant)


@router.get("/participants/{participant_id}", response_model=ParticipantDetail)
async def read_participant(participant_id: uuid.UUID, db: SessionDep) -> ParticipantDetail:
    """The profile, the stats and every booking, newest first."""
    participant = await service.get_participant(db, participant_id)
    stats = await service.participant_stats(db, [participant.id])
    return ParticipantDetail.model_validate(participant).model_copy(
        update={
            "stats": stats[participant.id],
            "history": await service.history(db, participant.id),
        }
    )


@router.patch(
    "/participants/{participant_id}", response_model=ParticipantDetail, dependencies=[MemberOnly]
)
async def update_participant(
    participant_id: uuid.UUID, payload: ParticipantUpdate, db: SessionDep
) -> ParticipantDetail:
    participant = await service.get_participant(db, participant_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(updates, ("name", "archived"))
    if "tags" in updates and updates["tags"] is None:
        updates["tags"] = []
    for field, value in updates.items():
        setattr(participant, field, value)
    await db.flush()
    await db.refresh(participant)
    return await read_participant(participant_id, db)


@router.delete(
    "/participants/{participant_id}", response_model=MessageResponse, dependencies=[AdminOnly]
)
async def delete_participant(participant_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    participant = await service.get_participant(db, participant_id)
    used = await service.count_bookings(db, participant_id=participant_id)
    if used:
        raise service.conflict(
            f"{participant.name} has {service.plural(used, 'booking')} — archive them instead"
        )
    await db.delete(participant)
    return MessageResponse(message="Participant deleted")


# --- Helpers --------------------------------------------------------------------


@router.get("/leaders", response_model=list[str])
async def list_leaders(db: SessionDep) -> list[str]:
    """Who runs sessions, for the "Led by" field's suggestions."""
    return await service.leaders(db)


@router.get("/tags", response_model=list[str])
async def list_tags(db: SessionDep) -> list[str]:
    """Every tag in use, most used first."""
    counts: dict[str, int] = {}
    for tags in (await db.execute(select(Participant.tags))).scalars():
        for tag in tags or []:
            counts[tag] = counts.get(tag, 0) + 1
    return sorted(counts, key=lambda tag: (-counts[tag], tag))
