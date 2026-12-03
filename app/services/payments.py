"""
Payments — money in (and back out) for the things the studio sells.

A payment is an income line in Money pointing at what it pays for: a booking,
a course block, a voucher or a sale (`money_entries.booking_id` …). A refund
is a `refund` line pointing at the same thing. Nothing is stored on the thing
itself: what was paid, refunded and is still due is summed from its lines
(and, for a booking or a block, from the vouchers redeemed on it) on every
read. So a booking can be paid in parts, an event in advances, and a booking
moved to November keeps its money in October, where it was paid.

The lines follow Money's own rules (`app/services/money.py:apply_rules`).
"""

import datetime as dt
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import Direction, EntryKind, MoneyEntry
from app.models.sales import Sale, SaleKind, SalesPoint, Voucher, VoucherStatus
from app.models.studio import (
    Booking,
    ClassSession,
    Client,
    ClientKind,
    Enrollment,
    EventType,
    Program,
    ProgramKind,
)
from app.schemas.studio import EntryBrief, PaymentIn, PaymentState, RefundIn
from app.services import money as money_service
from app.services.money import unprocessable

ZERO = Decimal(0)

TargetKind = Literal["booking", "enrollment", "voucher", "sale"]

LINK = {
    "booking": MoneyEntry.booking_id,
    "enrollment": MoneyEntry.enrollment_id,
    "voucher": MoneyEntry.voucher_id,
    "sale": MoneyEntry.sale_id,
}

WHAT = {
    "booking": "booking",
    "enrollment": "course block",
    "voucher": "voucher",
    "sale": "sale",
}

# The Money income category a payment lands in, by what it pays for. Found by
# name without the hint in brackets; "Other income" when renamed or archived.
EVENT_CATEGORY = {
    EventType.BIRTHDAY: "Birthday party",
    EventType.TEAM_BUILDING: "Team building",
    EventType.OTHER: "Other income",
}
PROGRAM_CATEGORY = {
    ProgramKind.WORKSHOP: "Workshop",
    ProgramKind.COURSE: "Course",
    ProgramKind.SERVICE: "Services",
}


def program_category(program: Program) -> str:
    if program.kind == ProgramKind.EVENT:
        return EVENT_CATEGORY[program.event_type or EventType.OTHER]
    return PROGRAM_CATEGORY[program.kind]


# --- Times ----------------------------------------------------------------------


def local(value: dt.datetime) -> dt.datetime:
    """A stored time on Belgrade's clock (SQLite hands it back without the offset)."""
    value = value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value
    return value.astimezone(clock.LOCAL_TZ)


def session_label(program: Program, found: ClassSession) -> str:
    """ "Wheel throwing · Thu 10 Dec 18:00" — or "· date to be set"."""
    if found.starts_at is None:
        return f"{found.title or program.name} · date to be set"
    at = local(found.starts_at)
    return f"{found.title or program.name} · {at:%a} {at.day} {at:%b %H:%M}"


def amount_text(amount: Decimal, currency: str) -> str:
    return f"{amount:,.0f} {currency}".replace(",", " ")


# --- Sums -------------------------------------------------------------------------


Sums = dict[uuid.UUID, dict[str, dict[str, Decimal]]]


async def sums_for(db: AsyncSession, kind: TargetKind, ids: list[uuid.UUID]) -> Sums:
    """Per thing, per currency: income and refunds pointing at it."""
    sums: Sums = defaultdict(lambda: defaultdict(lambda: defaultdict(Decimal)))
    if not ids:
        return sums
    column = LINK[kind]
    rows = await db.execute(
        select(column, MoneyEntry.currency, MoneyEntry.kind, func.sum(MoneyEntry.amount))
        .where(column.in_(ids), MoneyEntry.kind.in_([EntryKind.INCOME, EntryKind.REFUND]))
        .group_by(column, MoneyEntry.currency, MoneyEntry.kind)
    )
    for target_id, currency, entry_kind, total in rows:
        sums[target_id][currency][EntryKind(entry_kind).value] += Decimal(total or 0)
    return sums


async def entries_for(
    db: AsyncSession, kind: TargetKind, ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[MoneyEntry]]:
    """Their payment and refund lines, oldest first."""
    found: dict[uuid.UUID, list[MoneyEntry]] = defaultdict(list)
    if not ids:
        return found
    column = LINK[kind]
    rows = await db.execute(
        select(MoneyEntry).where(column.in_(ids)).order_by(MoneyEntry.date, MoneyEntry.created_at)
    )
    for entry in rows.scalars():
        found[getattr(entry, f"{kind}_id")].append(entry)
    return found


async def vouchers_on(
    db: AsyncSession, kind: Literal["booking", "enrollment"], ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[Voucher]]:
    found: dict[uuid.UUID, list[Voucher]] = defaultdict(list)
    if not ids:
        return found
    column = Voucher.redeemed_booking_id if kind == "booking" else Voucher.redeemed_enrollment_id
    for voucher in (
        await db.execute(select(Voucher).where(column.in_(ids)).order_by(Voucher.code))
    ).scalars():
        found[getattr(voucher, f"redeemed_{kind}_id")].append(voucher)
    return found


def state(
    total: Decimal | None,
    currency: str,
    sums: dict[str, dict[str, Decimal]] | None,
    vouchers: list[Voucher] | None = None,
    *,
    marked: bool = False,
) -> PaymentState:
    """What is owed and what came in, in the thing's currency. Marked paid
    (settled outside the book) owes nothing; with no price agreed it is
    `no_price`, whatever came in — an advance is not "paid"."""
    mine = (sums or {}).get(currency, {})
    income = mine.get("income", ZERO)
    refunded = mine.get("refund", ZERO)
    paid = income - refunded
    covered_by_vouchers = sum(
        (v.value for v in vouchers or [] if v.currency == currency), start=ZERO
    )
    covered = paid + covered_by_vouchers
    due = None if total is None else total - covered
    if marked and due is not None and due > 0:
        due = ZERO

    if marked:
        status = "paid"
    elif total is None:
        status = "no_price"
    elif covered >= total:
        status = "paid"
    elif covered > 0:
        status = "partly_paid"
    else:
        status = "unpaid"

    return PaymentState(
        total=None if total is None else float(total),
        paid=float(paid),
        refunded=float(refunded),
        vouchers=float(covered_by_vouchers),
        due=None if due is None else float(due),
        status=status,
    )


def settled(payment: PaymentState) -> bool:
    return payment.status == "paid"


async def enrollment_states(
    db: AsyncSession, blocks: list[Enrollment]
) -> dict[uuid.UUID, PaymentState]:
    ids = [b.id for b in blocks]
    sums = await sums_for(db, "enrollment", ids)
    vouchers = await vouchers_on(db, "enrollment", ids)
    return {b.id: state(b.total, b.currency, sums.get(b.id), vouchers.get(b.id)) for b in blocks}


async def booking_states(
    db: AsyncSession, bookings: list[Booking]
) -> dict[uuid.UUID, PaymentState]:
    """A booking's own state — or, for a class of a course block, the
    block's: an unpaid block leaves its classes unpaid."""
    ids = [b.id for b in bookings]
    sums = await sums_for(db, "booking", ids)
    vouchers = await vouchers_on(db, "booking", ids)
    block_ids = {b.enrollment_id for b in bookings if b.enrollment_id is not None}
    blocks = (
        list((await db.execute(select(Enrollment).where(Enrollment.id.in_(block_ids)))).scalars())
        if block_ids
        else []
    )
    of_block = await enrollment_states(db, blocks)
    return {
        b.id: of_block[b.enrollment_id]
        if b.enrollment_id is not None
        else state(b.total, b.currency, sums.get(b.id), vouchers.get(b.id), marked=b.marked_paid)
        for b in bookings
    }


# --- What a payment is for -----------------------------------------------------------


@dataclass
class Target:
    kind: TargetKind
    id: uuid.UUID
    obj: object
    client: Client | None
    currency: str
    total: Decimal | None
    # Shown on the Money line: "Studio · Wheel throwing · Thu 10 Dec 18:00"
    note: str
    categories: list[str] = field(default_factory=list)
    # Settled outside the book (a booking marked paid)
    marked: bool = False


async def target(
    db: AsyncSession,
    *,
    booking_id: uuid.UUID | None = None,
    enrollment_id: uuid.UUID | None = None,
    voucher_id: uuid.UUID | None = None,
    sale_id: uuid.UUID | None = None,
) -> Target:
    """Exactly one of the four, with what a payment for it needs to know."""
    given = [
        (kind, value)
        for kind, value in (
            ("booking", booking_id),
            ("enrollment", enrollment_id),
            ("voucher", voucher_id),
            ("sale", sale_id),
        )
        if value is not None
    ]
    if len(given) != 1:
        raise unprocessable("Say what it pays for: one booking, course block, voucher or sale")
    kind, value = given[0]

    if kind == "booking":
        booking = await db.get(Booking, value)
        if booking is None:
            raise unprocessable("That booking does not exist")
        if booking.enrollment_id is not None:
            raise unprocessable(
                "This class is paid with its course block — take the payment on the block"
            )
        found = await db.get(ClassSession, booking.session_id)
        program = await db.get(Program, found.program_id)
        return Target(
            kind=kind,
            id=booking.id,
            obj=booking,
            client=await db.get(Client, booking.client_id),
            currency=booking.currency,
            total=booking.total,
            note=f"Studio · {session_label(program, found)}",
            categories=[program_category(program)],
            marked=booking.marked_paid,
        )
    if kind == "enrollment":
        block = await db.get(Enrollment, value)
        if block is None:
            raise unprocessable("That course block does not exist")
        program = await db.get(Program, block.program_id)
        return Target(
            kind=kind,
            id=block.id,
            obj=block,
            client=await db.get(Client, block.client_id),
            currency=block.currency,
            total=block.total,
            note=f"Course block · {program.name} · from {block.starts_on.day} {block.starts_on:%b}",
            categories=["Course"],
        )
    if kind == "voucher":
        voucher = await db.get(Voucher, value)
        if voucher is None:
            raise unprocessable("That voucher does not exist")
        recipient = voucher.recipient_name
        if voucher.recipient_id is not None:
            recipient = (await db.get(Client, voucher.recipient_id)).name
        return Target(
            kind=kind,
            id=voucher.id,
            obj=voucher,
            client=await db.get(Client, voucher.buyer_id),
            currency=voucher.currency,
            total=voucher.value,
            note=f"Voucher {voucher.code}" + (f" for {recipient}" if recipient else ""),
            categories=["Voucher"],
        )
    sale = await db.get(Sale, value)
    if sale is None:
        raise unprocessable("That sale does not exist")
    point = await db.get(SalesPoint, sale.sales_point_id) if sale.sales_point_id else None
    note = f"Sale · {sale.description}" + (f" × {sale.quantity}" if sale.quantity > 1 else "")
    if point is not None:
        note += f" · {point.name}"
    return Target(
        kind=kind,
        id=sale.id,
        obj=sale,
        client=await db.get(Client, sale.client_id) if sale.client_id else None,
        currency=sale.currency,
        total=sale.total,
        note=note,
        categories=["Services" if sale.kind == SaleKind.SERVICE else "Product sale"],
    )


async def overpaid(db: AsyncSession, found: Target) -> str | None:
    """More came in than it costs: kept (a tip, a round number), and said."""
    payment = await target_state(db, found)
    if payment.due is None or payment.due >= 0 or found.marked:
        return None
    extra = amount_text(-Decimal(str(payment.due)), found.currency)
    return f"{extra} more than this {WHAT[found.kind]} costs has been paid"


async def target_state(db: AsyncSession, found: Target) -> PaymentState:
    sums = await sums_for(db, found.kind, [found.id])
    vouchers = (
        (await vouchers_on(db, found.kind, [found.id])).get(found.id)
        if found.kind in ("booking", "enrollment")
        else None
    )
    return state(found.total, found.currency, sums.get(found.id), vouchers, marked=found.marked)


# --- Writing the lines ------------------------------------------------------------------


async def record_payment(
    db: AsyncSession,
    found: Target,
    payload: PaymentIn,
    user_id: uuid.UUID | None,
    default_date: dt.date | None = None,
) -> MoneyEntry:
    """An income line for the thing: the amount still due unless given, the
    cash jar unless another account, today (or `default_date`) unless
    another day, the category that fits unless another, the client as the
    counterparty, "needs invoice" when a company pays."""
    amount = payload.amount
    if amount is None:
        due = (await target_state(db, found)).due
        if due is None or due <= 0:
            raise unprocessable(f"Nothing is due on this {WHAT[found.kind]} — give the amount paid")
        amount = Decimal(str(due))

    account = (
        await money_service.get_account(db, payload.account_id)
        if payload.account_id is not None
        else await money_service.default_account(db)
    )
    category_id = payload.category_id
    if category_id is None:
        category_id = (await money_service.find_category(db, Direction.INCOME, found.categories)).id

    client = found.client
    needs_invoice = payload.needs_invoice
    if needs_invoice is None and isinstance(found.obj, Booking):
        needs_invoice = found.obj.needs_invoice  # an event's orderer said it once
    if needs_invoice is None:
        needs_invoice = client is not None and client.kind == ClientKind.COMPANY

    entry = MoneyEntry(
        date=payload.date or default_date or clock.today(),
        kind=EntryKind.INCOME,
        amount=amount,
        currency=found.currency,
        account_id=account.id,
        category_id=category_id,
        counterparty=client.name if client else None,
        client_id=client.id if client else None,
        note=payload.note or found.note,
        needs_invoice=needs_invoice,
        created_by_id=user_id,
        **{f"{found.kind}_id": found.id},
    )
    await money_service.apply_rules(
        db,
        entry,
        {"date", "kind", "amount", "currency", "account_id", "category_id", "needs_invoice"},
        creating=True,
    )
    db.add(entry)
    await db.flush()
    if isinstance(found.obj, Voucher) and found.obj.status == VoucherStatus.REFUNDED:
        found.obj.status = VoucherStatus.SOLD  # paid again
        await db.flush()
    return entry


async def record_refund(
    db: AsyncSession, found: Target, payload: RefundIn, user_id: uuid.UUID | None
) -> MoneyEntry:
    """A refund line for the thing — at most what was paid for it — in the
    income category its last payment was in, so the refund reduces that
    income."""
    voucher = found.obj if isinstance(found.obj, Voucher) else None
    if voucher is not None and voucher.status == VoucherStatus.REDEEMED:
        raise unprocessable(
            f"Voucher {voucher.code} was used on {voucher.redeemed_on} — take it off first"
        )
    paid = Decimal(str((await target_state(db, found)).paid))
    if payload.amount > paid:
        raise unprocessable(
            f"{amount_text(paid, found.currency)} was paid for this {WHAT[found.kind]} — "
            "at most that can go back"
        )
    account = (
        await money_service.get_account(db, payload.account_id)
        if payload.account_id is not None
        else await money_service.default_account(db)
    )
    last = await db.scalar(
        select(MoneyEntry.category_id)
        .where(LINK[found.kind] == found.id, MoneyEntry.kind == EntryKind.INCOME)
        .order_by(MoneyEntry.date.desc(), MoneyEntry.created_at.desc())
        .limit(1)
    )
    category_id = (
        last or (await money_service.find_category(db, Direction.INCOME, found.categories)).id
    )
    client = found.client
    entry = MoneyEntry(
        date=payload.date or clock.today(),
        kind=EntryKind.REFUND,
        amount=payload.amount,
        currency=found.currency,
        account_id=account.id,
        category_id=category_id,
        counterparty=client.name if client else None,
        client_id=client.id if client else None,
        note=payload.note or f"Refund · {found.note}",
        created_by_id=user_id,
        **{f"{found.kind}_id": found.id},
    )
    await money_service.apply_rules(
        db,
        entry,
        {"date", "kind", "amount", "currency", "account_id", "category_id"},
        creating=True,
    )
    db.add(entry)
    await db.flush()
    if voucher is not None and payload.amount == paid:
        # All of it went back: the voucher is void
        voucher.status = VoucherStatus.REFUNDED
        await db.flush()
    return entry


def brief(entry: MoneyEntry | None) -> EntryBrief | None:
    return None if entry is None else EntryBrief.model_validate(entry)


async def lines_of(db: AsyncSession, kind: TargetKind, target_id: uuid.UUID) -> int:
    return (
        await db.scalar(select(func.count()).select_from(MoneyEntry).where(LINK[kind] == target_id))
        or 0
    )
