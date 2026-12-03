"""
Payments — money in for a booking, a course block, a voucher or a sale, and
money given back. Each is a Money line pointing at what it pays for; what is
paid and due is worked out from those lines (`app/services/payments.py`).
The flows that create a thing take their payment in the same request — these
two are for paying later (the rest of an event, the second half of a block).
"""

from fastapi import APIRouter, Depends, status

from app.api.deps import CurrentUser, MemberOnly, SessionDep, get_current_user
from app.schemas.studio import PaymentCreate, PaymentResult, RefundCreate
from app.services import payments as service

router = APIRouter(
    prefix="/studio",
    tags=["studio: payments"],
    dependencies=[Depends(get_current_user)],
)

TARGETS = ("booking_id", "enrollment_id", "voucher_id", "sale_id")


@router.post(
    "/payments",
    response_model=PaymentResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_payment(
    payload: PaymentCreate, db: SessionDep, current_user: CurrentUser
) -> PaymentResult:
    """The amount is what is still due unless given; the cash jar, today and
    the fitting income category unless others are named. More than is due
    is kept, with a `warning`."""
    found = await service.target(db, **payload.model_dump(include=set(TARGETS)))
    entry = await service.record_payment(db, found, payload, current_user.id)
    return PaymentResult(
        entry=service.brief(entry),
        target=found.kind,
        target_id=found.id,
        payment=await service.target_state(db, found),
        warning=await service.overpaid(db, found),
    )


@router.post(
    "/refunds",
    response_model=PaymentResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_refund(
    payload: RefundCreate, db: SessionDep, current_user: CurrentUser
) -> PaymentResult:
    """At most what was paid; it lowers the income of the category paid into."""
    found = await service.target(db, **payload.model_dump(include=set(TARGETS)))
    entry = await service.record_refund(db, found, payload, current_user.id)
    return PaymentResult(
        entry=service.brief(entry),
        target=found.kind,
        target_id=found.id,
        payment=await service.target_state(db, found),
    )
