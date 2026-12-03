"""
Events — a team building or a birthday party: a session of an event program,
booked by one payer (a company or a person) for a number of people at a price
(per person, or one sum). Advances are normal — paid weeks before, the rest
later or never — so they are simply its payments. An advance can be spent on
the event's materials before it happens: those expenses point at the
session, and the event shows what it earned (paid − costs).
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.money import EntryKind, MoneyEntry
from app.models.studio import Booking, BookingStatus, ClassSession, Program, ProgramKind
from app.schemas.studio import BookingCreate, EntryBrief, EventCreate, EventRead
from app.services import studio as studio_service
from app.services.money import unprocessable


async def create(
    db: AsyncSession, payload: EventCreate, user_id: uuid.UUID | None
) -> tuple[ClassSession, MoneyEntry | None, str | None]:
    program = await studio_service.get_program(db, payload.program_id)
    if program.kind != ProgramKind.EVENT:
        raise unprocessable(f"{program.name} is not an event")
    found = await studio_service.new_session(
        db,
        program,
        team_ids=payload.team_ids,
        **payload.model_dump(
            exclude_none=True, include={"starts_at", "ends_at", "duration_minutes", "title", "note"}
        ),
    )
    booking_fields = payload.model_dump(
        include={
            "client_id",
            "name",
            "phone",
            "email",
            "instagram",
            "kind",
            "channel",
            "adults",
            "children",
            "payer_attends",
            "adult_price",
            "child_price",
            "discount_amount",
            "discount_percent",
            "total",
        }
    )
    _, entry, warning = await studio_service.create_booking(
        db, found, BookingCreate(**booking_fields, payment=payload.advance), user_id
    )
    return found, entry, warning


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
