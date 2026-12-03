"""
Vouchers — sold (the money is income that day, a line pointing at the
voucher), then redeemed on a booking or a course block: the seat is paid by
the voucher, and no new money comes in.
"""

import datetime as dt
import uuid
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import MoneyEntry
from app.models.sales import Voucher, VoucherStatus
from app.models.studio import (
    Booking,
    BookingStatus,
    ClassSession,
    Client,
    Enrollment,
    Program,
    ProgramKind,
)
from app.schemas.sales import VoucherCreate, VoucherRead
from app.schemas.studio import EntryBrief
from app.services import clients as client_service
from app.services import payments
from app.services.money import unprocessable


async def get_voucher(db: AsyncSession, voucher_id: uuid.UUID) -> Voucher:
    voucher = await db.get(Voucher, voucher_id)
    if voucher is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Voucher not found")
    return voucher


async def next_code(db: AsyncSession, day: dt.date) -> str:
    """ "V-2026-014": the year's next number."""
    prefix = f"V-{day.year}-"
    taken = {
        code
        for code in (
            await db.execute(select(Voucher.code).where(Voucher.code.like(f"{prefix}%")))
        ).scalars()
    }
    number = len(taken) + 1
    while f"{prefix}{number:03d}" in taken:
        number += 1
    return f"{prefix}{number:03d}"


async def check_code(db: AsyncSession, code: str, except_id: uuid.UUID | None = None) -> None:
    query = select(Voucher.id).where(func.lower(Voucher.code) == code.lower())
    if except_id is not None:
        query = query.where(Voucher.id != except_id)
    if await db.scalar(query):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"There is already a voucher {code}"
        )


DEFAULT_KIND = ProgramKind.WORKSHOP


async def create(
    db: AsyncSession, payload: VoucherCreate, user_id: uuid.UUID | None
) -> tuple[Voucher, MoneyEntry | None]:
    """Sold: who bought it, who it is for, what for, for how much — and the
    money, which is income the day it is sold."""
    buyer = await client_service.resolve(db, payload.buyer, "who buys the voucher")
    recipient = (
        await client_service.get_client(db, payload.recipient_id)
        if payload.recipient_id is not None
        else None
    )
    program = None
    if payload.program_id is not None:
        program = await db.get(Program, payload.program_id)
        if program is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Program not found")
    value = payload.value if payload.value is not None else (program.price if program else None)
    if not value:
        raise unprocessable("Give the voucher's value")
    sold_on = payload.sold_on or clock.today()
    if payload.valid_until is not None and payload.valid_until < sold_on:
        raise unprocessable("The voucher would expire before it is sold")
    if payload.code:
        await check_code(db, payload.code)
    voucher = Voucher(
        code=payload.code or await next_code(db, sold_on),
        buyer_id=buyer.id,
        recipient_id=recipient.id if recipient else None,
        recipient_name=None if recipient else payload.recipient_name,
        program_kind=program.kind if program else payload.program_kind or DEFAULT_KIND,
        program_id=program.id if program else None,
        value=value,
        currency=payload.currency or (program.currency if program else "RSD"),
        channel=payload.channel or buyer.channel,
        sold_on=sold_on,
        valid_until=payload.valid_until,
        status=VoucherStatus.SOLD,
        note=payload.note,
    )
    db.add(voucher)
    await db.flush()
    entry = None
    if payload.payment is not None:
        entry = await payments.record_payment(
            db,
            await payments.target(db, voucher_id=voucher.id),
            payload.payment,
            user_id,
            default_date=sold_on,
        )
    return voucher, entry


async def update(db: AsyncSession, voucher: Voucher, updates: dict) -> None:
    for field in ("value", "status"):
        if field in updates and updates[field] is None:
            raise unprocessable(f"{field.capitalize()} cannot be empty")
    if "code" in updates:
        if not updates["code"]:
            raise unprocessable("Code cannot be empty")
        await check_code(db, updates["code"], except_id=voucher.id)
    if "status" in updates and updates["status"] != voucher.status:
        if updates["status"] == VoucherStatus.REDEEMED:
            raise unprocessable("A voucher is used on a booking or a course block — redeem it")
        if updates["status"] == VoucherStatus.REFUNDED:
            raise unprocessable("A voucher is refunded by giving its money back (a refund)")
        if voucher.status == VoucherStatus.REDEEMED:
            raise unprocessable(f"Voucher {voucher.code} is used — take it off first")
    if updates.get("recipient_id") is not None:
        await client_service.get_client(db, updates["recipient_id"])
        updates.setdefault("recipient_name", None)
    if updates.get("program_id") is not None:
        program = await db.get(Program, updates["program_id"])
        if program is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Program not found")
        updates["program_kind"] = program.kind
    for field, value in updates.items():
        setattr(voucher, field, value)
    if voucher.valid_until is not None and voucher.valid_until < voucher.sold_on:
        raise unprocessable("The voucher would expire before it is sold")
    await db.flush()


async def redeem(
    db: AsyncSession,
    voucher: Voucher,
    *,
    booking: Booking | None = None,
    enrollment: Enrollment | None = None,
    day: dt.date | None = None,
) -> str | None:
    """Uses the voucher on a booking (one seat) or a course block. Refused
    when it is used or expired, or in another currency; a voucher for
    another kind of program is allowed, and said."""
    if (booking is None) == (enrollment is None):
        raise unprocessable("A voucher is used on one booking or one course block")
    if voucher.status == VoucherStatus.REDEEMED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Voucher {voucher.code} was already used on {voucher.redeemed_on}",
        )
    if voucher.status == VoucherStatus.EXPIRED:
        raise unprocessable(f"Voucher {voucher.code} has expired")
    if voucher.status == VoucherStatus.REFUNDED:
        raise unprocessable(f"Voucher {voucher.code} was refunded — it cannot be used")
    # Only a voucher that was paid for covers a seat: otherwise the seat
    # would be paid by nothing
    payment = await payments.target_state(db, await payments.target(db, voucher_id=voucher.id))
    if payment.status != "paid":
        paid = payments.amount_text(Decimal(str(payment.paid)), voucher.currency)
        value = payments.amount_text(voucher.value, voucher.currency)
        raise unprocessable(
            f"Voucher {voucher.code} is not paid yet ({paid} of {value}) — record its payment first"
        )

    if booking is not None:
        if booking.status == BookingStatus.CANCELLED:
            raise unprocessable("This booking is cancelled")
        if booking.enrollment_id is not None:
            raise unprocessable("This class is paid with its course block — use it on the block")
        found = await db.get(ClassSession, booking.session_id)
        program = await db.get(Program, found.program_id)
        currency, client_id = booking.currency, booking.client_id
    else:
        program = await db.get(Program, enrollment.program_id)
        currency, client_id = enrollment.currency, enrollment.client_id

    if currency != voucher.currency:
        raise unprocessable(
            f"Voucher {voucher.code} is in {voucher.currency}, this is in {currency}"
        )
    warning = None
    if voucher.program_id is not None and voucher.program_id != program.id:
        wanted = await db.get(Program, voucher.program_id)
        warning = f"Voucher {voucher.code} was for {wanted.name}"
    elif voucher.program_kind is not None and voucher.program_kind != program.kind:
        warning = f"Voucher {voucher.code} was for a {voucher.program_kind.value}"

    voucher.status = VoucherStatus.REDEEMED
    voucher.redeemed_on = day or clock.today()
    voucher.redeemed_booking_id = booking.id if booking else None
    voucher.redeemed_enrollment_id = enrollment.id if enrollment else None
    # Who came with it, when the voucher did not name a profile
    if voucher.recipient_id is None and client_id != voucher.buyer_id:
        voucher.recipient_id = client_id
    await db.flush()
    return warning


async def unredeem(db: AsyncSession, voucher: Voucher) -> None:
    if voucher.status != VoucherStatus.REDEEMED:
        raise unprocessable(f"Voucher {voucher.code} is not used")
    voucher.status = VoucherStatus.SOLD
    voucher.redeemed_on = None
    voucher.redeemed_booking_id = None
    voucher.redeemed_enrollment_id = None
    await db.flush()


async def voucher_reads(db: AsyncSession, vouchers: list[Voucher]) -> list[VoucherRead]:
    if not vouchers:
        return []
    ids = [v.id for v in vouchers]
    people = {
        c.id: c.name
        for c in (
            await db.execute(
                select(Client).where(
                    Client.id.in_(
                        {v.buyer_id for v in vouchers}
                        | {v.recipient_id for v in vouchers if v.recipient_id}
                    )
                )
            )
        ).scalars()
    }
    programs = {
        p.id: p
        for p in (
            await db.execute(
                select(Program).where(
                    Program.id.in_({v.program_id for v in vouchers if v.program_id})
                )
            )
        ).scalars()
    }
    sums = await payments.sums_for(db, "voucher", ids)
    lines = await payments.entries_for(db, "voucher", ids)

    used_for: dict[uuid.UUID, str] = {}
    for v in vouchers:
        if v.redeemed_booking_id is not None:
            booking = await db.get(Booking, v.redeemed_booking_id)
            found = await db.get(ClassSession, booking.session_id)
            program = await db.get(Program, found.program_id)
            used_for[v.id] = payments.session_label(program, found)
        elif v.redeemed_enrollment_id is not None:
            block = await db.get(Enrollment, v.redeemed_enrollment_id)
            program = await db.get(Program, block.program_id)
            used_for[v.id] = f"Course block · {program.name}"

    return [
        VoucherRead(
            id=v.id,
            code=v.code,
            buyer_id=v.buyer_id,
            buyer_name=people[v.buyer_id],
            recipient_id=v.recipient_id,
            recipient_name=people.get(v.recipient_id) if v.recipient_id else v.recipient_name,
            program_kind=v.program_kind,
            program_id=v.program_id,
            program_name=programs[v.program_id].name if v.program_id else None,
            value=float(v.value),
            currency=v.currency,
            channel=v.channel,
            sold_on=v.sold_on,
            valid_until=v.valid_until,
            status=v.status,
            redeemed_on=v.redeemed_on,
            redeemed_booking_id=v.redeemed_booking_id,
            redeemed_enrollment_id=v.redeemed_enrollment_id,
            redeemed_for=used_for.get(v.id),
            payment=payments.state(v.value, v.currency, sums.get(v.id)),
            payments=[EntryBrief.model_validate(e) for e in lines.get(v.id, [])],
            note=v.note,
            created_at=v.created_at,
        )
        for v in vouchers
    ]


async def voucher_read(db: AsyncSession, voucher: Voucher) -> VoucherRead:
    [read] = await voucher_reads(db, [voucher])
    return read
