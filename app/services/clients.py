"""
Clients — the profiles Milica keeps (people and companies) and what is worked
out about them on every read: visits, moves, cancellations, no-shows, what
they paid, the vouchers they bought and received, their course blocks, first
and last visit, and whether they are a regular.

Someone "appears" on a booking as its payer (when the payer is one of the
seats) or as a named attendee; their status there is their own, or the
booking's. A payer who does not come (a company, a parent) still has the
booking in their history — but no visit.
"""

import datetime as dt
import uuid
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import EntryKind, MoneyEntry
from app.models.sales import Sale, Voucher
from app.models.studio import (
    Booking,
    BookingAttendee,
    BookingMove,
    BookingStatus,
    ClassSession,
    Client,
    ClientKind,
    Enrollment,
    EnrollmentMember,
    Program,
    SessionStatus,
)
from app.schemas.studio import (
    ClientRef,
    ClientStats,
    ClientVoucher,
    CurrencyAmount,
    EntryBrief,
    Visit,
)
from app.services import payments
from app.services.money import unprocessable

# Three visits make someone a regular — a course block counts as one visit
# (four classes of one block are one decision to come, not three)
REGULAR_VISITS = 3


def not_found(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found")


def as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


async def get_client(db: AsyncSession, client_id: uuid.UUID) -> Client:
    client = await db.get(Client, client_id)
    if client is None:
        raise not_found("Client")
    return client


async def resolve(db: AsyncSession, ref: ClientRef | None, who: str = "someone") -> Client:
    """Someone already in the book, or a new profile from the name typed."""
    if ref is not None and ref.client_id is not None:
        return await get_client(db, ref.client_id)
    if ref is not None and ref.name:
        client = Client(
            name=ref.name,
            phone=ref.phone,
            email=ref.email,
            instagram=ref.instagram,
            kind=ref.kind or ClientKind.PERSON,
            channel=ref.channel,
            tags=[],
        )
        db.add(client)
        await db.flush()
        return client
    raise unprocessable(f"Pick {who}, or type the name of someone new")


def matches(client: Client, needle: str) -> bool:
    """`q` in the name, phone, e-mail, Instagram handle or a tag."""
    needle = needle.strip().lower()
    if not needle:
        return True
    fields = [client.name, client.phone, client.email, client.instagram]
    return any(needle in (value or "").lower() for value in fields) or any(
        needle in tag for tag in client.tags or []
    )


# --- Appearances ------------------------------------------------------------------


@dataclass
class Appearance:
    client_id: uuid.UUID
    booking: Booking
    role: str  # payer / attendee
    attends: bool  # one of the seats
    status: BookingStatus
    found: ClassSession
    program: Program


async def appearances(db: AsyncSession, client_ids: list[uuid.UUID]) -> list[Appearance]:
    """Every booking each of them is on, as the payer or a named attendee."""
    if not client_ids:
        return []
    found: list[Appearance] = []
    rows = await db.execute(
        select(Booking, ClassSession, Program)
        .join(ClassSession, ClassSession.id == Booking.session_id)
        .join(Program, Program.id == ClassSession.program_id)
        .where(Booking.client_id.in_(client_ids))
    )
    for booking, session, program in rows:
        found.append(
            Appearance(
                booking.client_id,
                booking,
                "payer",
                booking.payer_attends,
                booking.status,
                session,
                program,
            )
        )
    rows = await db.execute(
        select(BookingAttendee, Booking, ClassSession, Program)
        .join(Booking, Booking.id == BookingAttendee.booking_id)
        .join(ClassSession, ClassSession.id == Booking.session_id)
        .join(Program, Program.id == ClassSession.program_id)
        .where(BookingAttendee.client_id.in_(client_ids))
    )
    for attendee, booking, session, program in rows:
        found.append(
            Appearance(
                attendee.client_id,
                booking,
                "attendee",
                True,
                attendee.status or booking.status,
                session,
                program,
            )
        )
    return found


async def move_counts(db: AsyncSession, booking_ids: set[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not booking_ids:
        return {}
    rows = await db.execute(
        select(BookingMove.booking_id, func.count())
        .where(BookingMove.booking_id.in_(booking_ids))
        .group_by(BookingMove.booking_id)
    )
    return dict(rows.all())


# --- Stats ---------------------------------------------------------------------------


async def stats(db: AsyncSession, client_ids: list[uuid.UUID]) -> dict[uuid.UUID, ClientStats]:
    result = {cid: ClientStats() for cid in client_ids}
    if not client_ids:
        return result

    seen = await appearances(db, client_ids)
    moves = await move_counts(db, {a.booking.id for a in seen})
    now = clock.now().astimezone(dt.UTC)
    programs: dict[uuid.UUID, list[str]] = defaultdict(list)
    first: dict[uuid.UUID, dt.datetime] = {}
    last: dict[uuid.UUID, dt.datetime] = {}
    upcoming: dict[uuid.UUID, dt.datetime] = {}
    # What makes a regular: each visit, but a course block once
    distinct: dict[uuid.UUID, set] = defaultdict(set)

    for a in seen:
        s = result[a.client_id]
        starts_at = as_utc(a.found.starts_at)
        s.moved += moves.get(a.booking.id, 0)
        if a.status == BookingStatus.CANCELLED:
            s.cancelled += 1
            continue
        s.bookings += 1
        if not a.attends:
            continue
        if a.status == BookingStatus.NO_SHOW:
            s.no_shows += 1
        elif a.status == BookingStatus.ATTENDED:
            s.visits += 1
            distinct[a.client_id].add(a.booking.enrollment_id or a.booking.id)
            if starts_at is not None:
                first[a.client_id] = min(first.get(a.client_id, starts_at), starts_at)
                last[a.client_id] = max(last.get(a.client_id, starts_at), starts_at)
            if a.program.name not in programs[a.client_id]:
                programs[a.client_id].append(a.program.name)
        elif a.status == BookingStatus.BOOKED and a.found.status == SessionStatus.PLANNED:
            if starts_at is None:
                s.upcoming += 1  # booked, the date still to be set
            elif starts_at >= now:
                s.upcoming += 1
                upcoming[a.client_id] = min(upcoming.get(a.client_id, starts_at), starts_at)

    paid: dict[uuid.UUID, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for cid, currency, kind, total in await db.execute(
        select(
            MoneyEntry.client_id, MoneyEntry.currency, MoneyEntry.kind, func.sum(MoneyEntry.amount)
        )
        .where(
            MoneyEntry.client_id.in_(client_ids),
            MoneyEntry.kind.in_([EntryKind.INCOME, EntryKind.REFUND]),
        )
        .group_by(MoneyEntry.client_id, MoneyEntry.currency, MoneyEntry.kind)
    ):
        sign = 1 if EntryKind(kind) == EntryKind.INCOME else -1
        paid[cid][currency] += sign * Decimal(total or 0)

    bought = dict(
        (
            await db.execute(
                select(Voucher.buyer_id, func.count())
                .where(Voucher.buyer_id.in_(client_ids))
                .group_by(Voucher.buyer_id)
            )
        ).all()
    )
    received = dict(
        (
            await db.execute(
                select(Voucher.recipient_id, func.count())
                .where(Voucher.recipient_id.in_(client_ids))
                .group_by(Voucher.recipient_id)
            )
        ).all()
    )
    blocks: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for enrollment_id, cid in await db.execute(
        select(Enrollment.id, Enrollment.client_id).where(Enrollment.client_id.in_(client_ids))
    ):
        blocks[cid].add(enrollment_id)
    for enrollment_id, cid in await db.execute(
        select(EnrollmentMember.enrollment_id, EnrollmentMember.client_id).where(
            EnrollmentMember.client_id.in_(client_ids)
        )
    ):
        blocks[cid].add(enrollment_id)

    for cid, s in result.items():
        s.regular = len(distinct.get(cid, ())) >= REGULAR_VISITS
        s.programs = programs.get(cid, [])
        s.first_visit = payments.local(first[cid]) if cid in first else None
        s.last_visit = payments.local(last[cid]) if cid in last else None
        s.next_session = payments.local(upcoming[cid]) if cid in upcoming else None
        s.paid = [
            CurrencyAmount(currency=currency, amount=float(amount))
            for currency, amount in sorted(paid.get(cid, {}).items(), key=lambda i: i[0] != "RSD")
        ]
        s.vouchers_bought = bought.get(cid, 0)
        s.vouchers_received = received.get(cid, 0)
        s.course_blocks = len(blocks.get(cid, set()))
    return result


# --- A profile's history -------------------------------------------------------------


async def history(db: AsyncSession, client_id: uuid.UUID) -> list[Visit]:
    """Every booking they are on, newest session first."""
    seen = await appearances(db, [client_id])
    bookings = list({a.booking.id: a.booking for a in seen}.values())
    states = await payments.booking_states(db, bookings)
    moves = await move_counts(db, {b.id for b in bookings})
    # Newest first; those whose date is still to be set on top
    seen.sort(
        key=lambda a: (a.found.starts_at is None, as_utc(a.found.starts_at) or dt.datetime.min),
        reverse=True,
    )
    return [
        Visit(
            booking_id=a.booking.id,
            session_id=a.found.id,
            starts_at=payments.local(a.found.starts_at) if a.found.starts_at else None,
            program_id=a.program.id,
            program_name=a.program.name,
            program_kind=a.program.kind,
            program_color=a.program.color,
            title=a.found.title,
            session_status=a.found.status,
            role=a.role,
            status=a.status,
            seats=a.booking.adults + a.booking.children,
            total=None if a.booking.total is None else float(a.booking.total),
            currency=a.booking.currency,
            payment_status=states[a.booking.id].status,
            moved=moves.get(a.booking.id, 0),
            enrollment_id=a.booking.enrollment_id,
        )
        for a in seen
    ]


async def payment_lines(db: AsyncSession, client_id: uuid.UUID) -> list[EntryBrief]:
    rows = await db.execute(
        select(MoneyEntry)
        .where(MoneyEntry.client_id == client_id)
        .order_by(MoneyEntry.date.desc(), MoneyEntry.created_at.desc())
        .limit(500)
    )
    return [EntryBrief.model_validate(entry) for entry in rows.scalars()]


async def vouchers_of(db: AsyncSession, client_id: uuid.UUID) -> list[ClientVoucher]:
    rows = list(
        (
            await db.execute(
                select(Voucher)
                .where(or_(Voucher.buyer_id == client_id, Voucher.recipient_id == client_id))
                .order_by(Voucher.sold_on.desc())
            )
        ).scalars()
    )
    names = {
        c.id: c.name
        for c in (
            await db.execute(
                select(Client).where(
                    Client.id.in_(
                        {v.buyer_id for v in rows}
                        | {v.recipient_id for v in rows if v.recipient_id}
                    )
                )
            )
        ).scalars()
    }
    found: list[ClientVoucher] = []
    for v in rows:
        recipient = names.get(v.recipient_id) if v.recipient_id else v.recipient_name
        if v.buyer_id == client_id:
            found.append(_voucher(v, "bought", recipient))
        if v.recipient_id == client_id:
            found.append(_voucher(v, "received", names.get(v.buyer_id)))
    return found


def _voucher(v: Voucher, role: str, other: str | None) -> ClientVoucher:
    return ClientVoucher(
        id=v.id,
        code=v.code,
        role=role,
        value=float(v.value),
        currency=v.currency,
        status=v.status.value,
        sold_on=v.sold_on,
        other_name=other,
    )


async def uses_of(db: AsyncSession, client_id: uuid.UUID) -> int:
    """Everything that hangs off a profile — while any does, archive it."""
    total = 0
    for query in (
        select(func.count()).select_from(Booking).where(Booking.client_id == client_id),
        select(func.count())
        .select_from(BookingAttendee)
        .where(BookingAttendee.client_id == client_id),
        select(func.count()).select_from(Enrollment).where(Enrollment.client_id == client_id),
        select(func.count())
        .select_from(EnrollmentMember)
        .where(EnrollmentMember.client_id == client_id),
        select(func.count())
        .select_from(Voucher)
        .where(or_(Voucher.buyer_id == client_id, Voucher.recipient_id == client_id)),
        select(func.count()).select_from(Sale).where(Sale.client_id == client_id),
        select(func.count()).select_from(MoneyEntry).where(MoneyEntry.client_id == client_id),
    ):
        total += await db.scalar(query) or 0
    return total
