"""
Course blocks — a course is paid per block of 4 classes, not per month.

A block is bought by a payer for one or more members ("Ljiljana and her two
daughters, 25 000 instead of 27 000"). Each class is a booking of one member
on a session of the course, pointing at the block (and paid by it). People
reschedule a lot: a class cancelled in time is not used and can be made up on
any other session of the same course; a class attended or missed without
notice (a no-show) is used.
"""

import datetime as dt
import uuid
from collections import defaultdict
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import MoneyEntry
from app.models.sales import Voucher
from app.models.studio import (
    Booking,
    BookingStatus,
    ClassSession,
    Client,
    Enrollment,
    EnrollmentMember,
    EnrollmentStatus,
    Program,
    ProgramKind,
    SessionStatus,
)
from app.schemas.studio import (
    ClassIn,
    ClientBrief,
    EnrollmentClass,
    EnrollmentCreate,
    EnrollmentMemberRead,
    EnrollmentRead,
    EntryBrief,
    MembersIn,
    ProgramBrief,
    VoucherBrief,
)
from app.services import clients as client_service
from app.services import payments
from app.services import studio as studio_service
from app.services import vouchers as voucher_service
from app.services.money import unprocessable

DEFAULT_CLASSES = 4


async def get_enrollment(db: AsyncSession, enrollment_id: uuid.UUID) -> Enrollment:
    block = await db.get(Enrollment, enrollment_id)
    if block is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Course block not found")
    return block


async def member_ids(db: AsyncSession, block_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        (
            await db.execute(
                select(EnrollmentMember.client_id).where(EnrollmentMember.enrollment_id == block_id)
            )
        ).scalars()
    )


def recompute(block: Enrollment, members: int, given_total: Decimal | None = None) -> None:
    """Price × members − discount. A total below that is the discount (a
    family price); above it, the price per member rises to total ÷ members."""
    base = None if block.price is None else block.price * members
    lump = block.price is None and (given_total is not None or block.total is not None)

    def raise_price(total: Decimal) -> Decimal:
        block.price = studio_service.per_seat(total, members)
        return block.price * members

    studio_service.apply_discount(block, base, given_total, lump_sum=lump, raise_price=raise_price)


async def sessions_for(
    db: AsyncSession,
    program: Program,
    classes: int,
    first_session_id: uuid.UUID | None,
    session_ids: list[uuid.UUID] | None,
) -> tuple[list[ClassSession], str | None]:
    """The sessions a new block's classes go on: the ones named, or the
    course's next `classes` sessions from the first one."""
    if session_ids:
        if len(set(session_ids)) > classes:
            raise unprocessable(f"A block is {classes} classes — pick at most {classes} sessions")
        chosen = []
        for session_id in dict.fromkeys(session_ids):
            found = await studio_service.get_session(db, session_id)
            if found.program_id != program.id:
                raise unprocessable(f"Pick sessions of {program.name}")
            if found.status == SessionStatus.CANCELLED:
                raise unprocessable("One of those sessions is cancelled")
            chosen.append(found)
        return sorted(chosen, key=lambda s: studio_service.from_db(s.starts_at)), None
    if first_session_id is None:
        return [], None
    first = await studio_service.get_session(db, first_session_id)
    if first.program_id != program.id:
        raise unprocessable(f"Pick a session of {program.name}")
    chosen = list(
        (
            await db.execute(
                select(ClassSession)
                .where(
                    ClassSession.program_id == program.id,
                    ClassSession.starts_at >= first.starts_at,
                    ClassSession.status != SessionStatus.CANCELLED,
                )
                .order_by(ClassSession.starts_at)
                .limit(classes)
            )
        ).scalars()
    )
    warning = None
    if len(chosen) < classes:
        warning = (
            f"Only {studio_service.plural(len(chosen), 'session')} of {program.name} "
            f"planned from then — book the other classes when they are"
        )
    return chosen, warning


def class_booking(block: Enrollment, client_id: uuid.UUID, found: ClassSession, makeup: bool):
    return Booking(
        session_id=found.id,
        client_id=client_id,
        payer_attends=True,
        status=BookingStatus.BOOKED,
        adults=1,
        children=0,
        cancelled_adults=0,
        cancelled_children=0,
        currency=block.currency,
        marked_paid=False,
        enrollment_id=block.id,
        is_makeup=makeup,
    )


async def create(
    db: AsyncSession, payload: EnrollmentCreate, user_id: uuid.UUID | None
) -> tuple[Enrollment, MoneyEntry | None, str | None]:
    program = await studio_service.get_program(db, payload.program_id)
    if program.kind != ProgramKind.COURSE:
        raise unprocessable(f"{program.name} is not a course — a block is for a course")
    if program.archived:
        raise unprocessable(f"{program.name} is archived")
    payer = await client_service.resolve(db, payload, "who pays for the block")
    members: list[Client] = []
    for ref in payload.members:
        member = await client_service.resolve(db, ref, "who the block is for")
        if member.id not in {m.id for m in members}:
            members.append(member)
    members = members or [payer]

    classes = payload.classes_per_block or program.classes_per_block or DEFAULT_CLASSES
    chosen, warning = await sessions_for(
        db, program, classes, payload.first_session_id, payload.session_ids
    )
    block = Enrollment(
        program_id=program.id,
        client_id=payer.id,
        classes_per_block=classes,
        # A family price is a `total` below price × members: the discount
        price=studio_service.first_of(payload.price, program.price),
        discount_amount=payload.discount_amount,
        discount_percent=payload.discount_percent,
        currency=payload.currency or program.currency,
        starts_on=payload.starts_on
        or (studio_service.local(chosen[0].starts_at).date() if chosen else clock.today()),
        note=payload.note,
    )
    recompute(block, len(members), payload.total)
    db.add(block)
    await db.flush()
    for member in members:
        db.add(EnrollmentMember(enrollment_id=block.id, client_id=member.id))
    for found in chosen:
        for member in members:
            await studio_service.check_free(db, found.id, member)
            db.add(class_booking(block, member.id, found, makeup=False))
    await db.flush()

    warnings = [warning]
    for voucher_id in payload.voucher_ids:
        voucher = await voucher_service.get_voucher(db, voucher_id)
        warnings.append(await voucher_service.redeem(db, voucher, enrollment=block))

    entry = None
    if payload.payment is not None:
        target = await payments.target(db, enrollment_id=block.id)
        entry = await payments.record_payment(db, target, payload.payment, user_id)
        warnings.append(await payments.overpaid(db, target))
    return block, entry, "; ".join(w for w in warnings if w) or None


async def class_counts(
    db: AsyncSession, block: Enrollment
) -> tuple[list[Booking], dict[uuid.UUID, dict[BookingStatus, int]]]:
    bookings = list(
        (await db.execute(select(Booking).where(Booking.enrollment_id == block.id))).scalars()
    )
    counts: dict[uuid.UUID, dict[BookingStatus, int]] = defaultdict(lambda: defaultdict(int))
    for booking in bookings:
        counts[booking.client_id][booking.status] += 1
    return bookings, counts


async def add_class(db: AsyncSession, block: Enrollment, payload: ClassIn) -> Booking:
    """A class for a member on a session of the same course — a make-up for
    one cancelled, or one not booked yet. Only while the member has classes
    left to schedule."""
    if block.status != EnrollmentStatus.ACTIVE:
        raise unprocessable(f"This block is {block.status.value}")
    if payload.client_id not in await member_ids(db, block.id):
        raise unprocessable("That person is not on this block")
    found = await studio_service.get_session(db, payload.session_id)
    program = await studio_service.get_program(db, block.program_id)
    if found.program_id != block.program_id:
        raise unprocessable(f"A class of this block is a session of {program.name}")
    if found.status == SessionStatus.CANCELLED:
        raise unprocessable("That session is cancelled")
    member = await client_service.get_client(db, payload.client_id)
    _, counts = await class_counts(db, block)
    mine = counts.get(member.id, {})
    scheduled = sum(n for s, n in mine.items() if s != BookingStatus.CANCELLED)
    if scheduled >= block.classes_per_block:
        raise unprocessable(
            f"{member.name} has no class left to schedule in this block "
            f"({scheduled} of {block.classes_per_block} used or booked)"
        )
    await studio_service.check_free(db, found.id, member)
    booking = class_booking(block, member.id, found, makeup=payload.makeup)
    db.add(booking)
    await db.flush()
    return booking


async def add_members(db: AsyncSession, block: Enrollment, payload: MembersIn) -> None:
    """More people on the block, booked on the sessions named or on the
    block's classes still ahead; the total follows (price per member)."""
    if block.status != EnrollmentStatus.ACTIVE:
        raise unprocessable(f"This block is {block.status.value}")
    program = await studio_service.get_program(db, block.program_id)
    existing = await member_ids(db, block.id)
    added: list[Client] = []
    for ref in payload.members:
        member = await client_service.resolve(db, ref, "who joins the block")
        if member.id in existing or member.id in {m.id for m in added}:
            raise studio_service.conflict(f"{member.name} is already on this block")
        added.append(member)
    if payload.session_ids:
        chosen, _ = await sessions_for(
            db, program, block.classes_per_block, None, payload.session_ids
        )
    else:
        chosen = list(
            (
                await db.execute(
                    select(ClassSession)
                    .where(
                        ClassSession.id.in_(
                            select(Booking.session_id).where(
                                Booking.enrollment_id == block.id,
                                Booking.status == BookingStatus.BOOKED,
                            )
                        ),
                        ClassSession.status != SessionStatus.CANCELLED,
                    )
                    .order_by(ClassSession.starts_at)
                    .limit(block.classes_per_block)
                )
            ).scalars()
        )
    for member in added:
        db.add(EnrollmentMember(enrollment_id=block.id, client_id=member.id))
        for found in chosen:
            await studio_service.check_free(db, found.id, member)
            db.add(class_booking(block, member.id, found, makeup=False))
    recompute(block, len(existing) + len(added))
    await db.flush()


async def cancel_block(db: AsyncSession, block: Enrollment) -> None:
    """The block is off: its classes still ahead are cancelled and a voucher
    used on it is free again."""
    for booking in (
        await db.execute(
            select(Booking).where(
                Booking.enrollment_id == block.id, Booking.status == BookingStatus.BOOKED
            )
        )
    ).scalars():
        booking.status = BookingStatus.CANCELLED
    for voucher in (
        await db.execute(select(Voucher).where(Voucher.redeemed_enrollment_id == block.id))
    ).scalars():
        await voucher_service.unredeem(db, voucher)
    await db.flush()


async def enrollment_reads(db: AsyncSession, blocks: list[Enrollment]) -> list[EnrollmentRead]:
    if not blocks:
        return []
    ids = [b.id for b in blocks]
    programs = {
        p.id: p
        for p in (
            await db.execute(select(Program).where(Program.id.in_({b.program_id for b in blocks})))
        ).scalars()
    }
    members: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for enrollment_id, client_id in await db.execute(
        select(EnrollmentMember.enrollment_id, EnrollmentMember.client_id).where(
            EnrollmentMember.enrollment_id.in_(ids)
        )
    ):
        members[enrollment_id].append(client_id)
    classes: dict[uuid.UUID, list[tuple[Booking, ClassSession]]] = defaultdict(list)
    for booking, found in await db.execute(
        select(Booking, ClassSession)
        .join(ClassSession, ClassSession.id == Booking.session_id)
        .where(Booking.enrollment_id.in_(ids))
        .order_by(ClassSession.starts_at)
    ):
        classes[booking.enrollment_id].append((booking, found))
    people = {
        c.id: c
        for c in (
            await db.execute(
                select(Client).where(
                    Client.id.in_(
                        {b.client_id for b in blocks}
                        | {cid for found in members.values() for cid in found}
                    )
                )
            )
        ).scalars()
    }
    sums = await payments.sums_for(db, "enrollment", ids)
    lines = await payments.entries_for(db, "enrollment", ids)
    vouchers = await payments.vouchers_on(db, "enrollment", ids)

    reads = []
    for block in blocks:
        rows = []
        for client_id in members.get(block.id, []):
            mine = [b for b, _ in classes.get(block.id, []) if b.client_id == client_id]
            count = defaultdict(int)
            for booking in mine:
                count[booking.status] += 1
            attended = count[BookingStatus.ATTENDED]
            no_shows = count[BookingStatus.NO_SHOW]
            booked = count[BookingStatus.BOOKED]
            used = attended + no_shows
            rows.append(
                EnrollmentMemberRead(
                    client_id=client_id,
                    name=people[client_id].name,
                    used=used,
                    attended=attended,
                    no_shows=no_shows,
                    booked=booked,
                    cancelled=count[BookingStatus.CANCELLED],
                    left=max(block.classes_per_block - used, 0),
                    to_schedule=max(block.classes_per_block - used - booked, 0),
                )
            )
        rows.sort(key=lambda r: r.name.lower())
        reads.append(
            EnrollmentRead(
                id=block.id,
                program=ProgramBrief.model_validate(programs[block.program_id]),
                client=ClientBrief.model_validate(people[block.client_id]),
                members=rows,
                classes_per_block=block.classes_per_block,
                price=studio_service.number(block.price),
                discount_amount=studio_service.number(block.discount_amount),
                discount_percent=studio_service.number(block.discount_percent),
                total=studio_service.number(block.total),
                currency=block.currency,
                payment=payments.state(
                    block.total, block.currency, sums.get(block.id), vouchers.get(block.id)
                ),
                payments=[EntryBrief.model_validate(e) for e in lines.get(block.id, [])],
                vouchers=[
                    VoucherBrief(id=v.id, code=v.code, value=float(v.value), currency=v.currency)
                    for v in vouchers.get(block.id, [])
                ],
                classes=[
                    EnrollmentClass(
                        booking_id=booking.id,
                        session_id=found.id,
                        starts_at=studio_service.local(found.starts_at),
                        client_id=booking.client_id,
                        status=booking.status,
                        is_makeup=booking.is_makeup,
                    )
                    for booking, found in classes.get(block.id, [])
                ],
                starts_on=block.starts_on,
                status=block.status,
                note=block.note,
                created_at=block.created_at,
            )
        )
    return reads


async def enrollment_read(db: AsyncSession, block: Enrollment) -> EnrollmentRead:
    [read] = await enrollment_reads(db, [block])
    return read


def starts_between(start: dt.date | None, end: dt.date | None) -> list:
    filters = []
    if start is not None:
        filters.append(Enrollment.starts_on >= start)
    if end is not None:
        filters.append(Enrollment.starts_on <= end)
    return filters
