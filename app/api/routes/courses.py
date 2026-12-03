"""
Course blocks — a block of a course's classes bought at once (4 unless the
program says otherwise), for one or more members, paid as one. Classes are
bookings on the course's sessions; a cancelled one can be made up on another
session. The rules live in `app/services/enrollments.py`.
"""

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select

from app.api.deps import CurrentUser, MemberOnly, SessionDep, get_current_user
from app.models.sales import Voucher
from app.models.studio import Booking, BookingStatus, Enrollment, EnrollmentStatus
from app.schemas.auth import MessageResponse
from app.schemas.studio import (
    ClassIn,
    EnrollmentCreate,
    EnrollmentResult,
    EnrollmentUpdate,
    MembersIn,
)
from app.services import enrollments as service
from app.services import payments
from app.services import studio as studio_service
from app.services.money import unprocessable

router = APIRouter(
    prefix="/studio/enrollments",
    tags=["studio: course blocks"],
    dependencies=[Depends(get_current_user)],
)


@router.get("", response_model=list[EnrollmentResult])
async def list_enrollments(
    db: SessionDep,
    program_id: uuid.UUID | None = None,
    client_id: uuid.UUID | None = Query(default=None, description="The payer or a member"),
    block_status: EnrollmentStatus | None = Query(default=None, alias="status"),
    start: dt.date | None = Query(default=None, alias="from", description="Starts on or after"),
    end: dt.date | None = Query(default=None, alias="to", description="Starts on or before"),
) -> list[EnrollmentResult]:
    """Newest first."""
    query = select(Enrollment).where(*service.starts_between(start, end))
    if program_id is not None:
        query = query.where(Enrollment.program_id == program_id)
    if block_status is not None:
        query = query.where(Enrollment.status == block_status)
    blocks = list(
        (
            await db.execute(query.order_by(Enrollment.starts_on.desc(), Enrollment.created_at))
        ).scalars()
    )
    if client_id is not None:
        mine = []
        for block in blocks:
            if block.client_id == client_id or client_id in await service.member_ids(db, block.id):
                mine.append(block)
        blocks = mine
    return [
        EnrollmentResult(enrollment=read) for read in await service.enrollment_reads(db, blocks)
    ]


@router.post(
    "",
    response_model=EnrollmentResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_enrollment(
    payload: EnrollmentCreate, db: SessionDep, current_user: CurrentUser
) -> EnrollmentResult:
    """A block in one request: who pays, for whom, the classes booked, the
    price, a payment taken and vouchers used."""
    block, entry, warning = await service.create(db, payload, current_user.id)
    return EnrollmentResult(
        enrollment=await service.enrollment_read(db, block),
        warning=warning,
        entry=payments.brief(entry),
    )


@router.get("/{enrollment_id}", response_model=EnrollmentResult)
async def read_enrollment(enrollment_id: uuid.UUID, db: SessionDep) -> EnrollmentResult:
    block = await service.get_enrollment(db, enrollment_id)
    return EnrollmentResult(enrollment=await service.enrollment_read(db, block))


@router.patch("/{enrollment_id}", response_model=EnrollmentResult, dependencies=[MemberOnly])
async def update_enrollment(
    enrollment_id: uuid.UUID, payload: EnrollmentUpdate, db: SessionDep
) -> EnrollmentResult:
    """The price, discount or total (the total follows), the number of
    classes (not below what a member used or booked), the status, the note."""
    block = await service.get_enrollment(db, enrollment_id)
    updates = payload.model_dump(exclude_unset=True)
    for field in ("classes_per_block", "starts_on", "status"):
        if field in updates and updates[field] is None:
            raise unprocessable(f"{field.replace('_', ' ').capitalize()} cannot be empty")

    if "classes_per_block" in updates:
        _, counts = await service.class_counts(db, block)
        most = max(
            (
                sum(n for s, n in mine.items() if s != BookingStatus.CANCELLED)
                for mine in counts.values()
            ),
            default=0,
        )
        if updates["classes_per_block"] < most:
            raise unprocessable(
                f"A member already used or booked {most} classes — the block cannot be smaller"
            )

    given_total = updates.pop("total", None)
    if updates.get("discount_amount") is not None:
        block.discount_percent = None
    if updates.get("discount_percent") is not None:
        block.discount_amount = None
    if (
        updates.get("status") == EnrollmentStatus.CANCELLED
        and block.status != EnrollmentStatus.CANCELLED
    ):
        await service.cancel_block(db, block)
    for field, value in updates.items():
        setattr(block, field, value)
    service.recompute(block, len(await service.member_ids(db, block.id)), given_total)
    await db.flush()
    return EnrollmentResult(enrollment=await service.enrollment_read(db, block))


@router.delete("/{enrollment_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_enrollment(enrollment_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    """A block made by mistake, with its classes. Refused once money, a
    voucher or a class that happened hangs off it — cancel it instead."""
    block = await service.get_enrollment(db, enrollment_id)
    if await payments.lines_of(db, "enrollment", block.id):
        raise studio_service.conflict("Money was paid on this block — set it cancelled instead")
    if await db.scalar(select(Voucher.id).where(Voucher.redeemed_enrollment_id == block.id)):
        raise studio_service.conflict("A voucher was used on this block — take it off first")
    if await db.scalar(
        select(Booking.id).where(
            Booking.enrollment_id == block.id,
            Booking.status.in_([BookingStatus.ATTENDED, BookingStatus.NO_SHOW]),
        )
    ):
        raise studio_service.conflict("Classes of this block happened — set it cancelled instead")
    await db.delete(block)
    return MessageResponse(message="Course block deleted")


@router.post(
    "/{enrollment_id}/members",
    response_model=EnrollmentResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def add_members(
    enrollment_id: uuid.UUID, payload: MembersIn, db: SessionDep
) -> EnrollmentResult:
    """Someone joins the block: booked on its classes still ahead (or the
    sessions named); the total grows by the price per member."""
    block = await service.get_enrollment(db, enrollment_id)
    await service.add_members(db, block, payload)
    return EnrollmentResult(enrollment=await service.enrollment_read(db, block))


@router.post(
    "/{enrollment_id}/classes",
    response_model=EnrollmentResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def add_class(enrollment_id: uuid.UUID, payload: ClassIn, db: SessionDep) -> EnrollmentResult:
    """A class for a member on another session of the course — a make-up
    for one cancelled, or one not booked yet."""
    block = await service.get_enrollment(db, enrollment_id)
    booking = await service.add_class(db, block, payload)
    found = await studio_service.get_session(db, booking.session_id)
    return EnrollmentResult(
        enrollment=await service.enrollment_read(db, block),
        warning=await studio_service.capacity_warning(db, found),
    )
