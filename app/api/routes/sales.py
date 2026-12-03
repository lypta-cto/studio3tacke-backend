"""
Sales — gift vouchers (sold, then used), the product catalogue, the sales
points that sell her work (the studio first) and the sales themselves (a
piece, or a service such as kiln firing). Each one's payments are Money
lines pointing at it. Reading needs a session, writing `member`.
"""

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, or_, select

from app.api.deps import CurrentUser, MemberOnly, SessionDep, get_current_user
from app.models.sales import (
    Product,
    Sale,
    SaleKind,
    SalesPoint,
    SalesPointKind,
    Voucher,
    VoucherStatus,
)
from app.schemas.auth import MessageResponse
from app.schemas.sales import (
    ProductCreate,
    ProductRead,
    ProductUpdate,
    SaleCreate,
    SaleRead,
    SaleResult,
    SalesPointCreate,
    SalesPointRead,
    SalesPointUpdate,
    SaleUpdate,
    VoucherCreate,
    VoucherRead,
    VoucherRedeem,
    VoucherResult,
    VoucherUpdate,
)
from app.services import clients as client_service
from app.services import enrollments as enrollment_service
from app.services import payments
from app.services import sales as service
from app.services import studio as studio_service
from app.services import vouchers as voucher_service
from app.services.money import unprocessable

router = APIRouter(
    prefix="/studio",
    tags=["studio: sales"],
    dependencies=[Depends(get_current_user)],
)


def no_empty(updates: dict, fields: tuple[str, ...]) -> None:
    for field in fields:
        if field in updates and updates[field] is None:
            raise unprocessable(f"{field.replace('_', ' ').capitalize()} cannot be empty")


# --- Vouchers ----------------------------------------------------------------------


@router.get("/vouchers", response_model=list[VoucherRead])
async def list_vouchers(
    db: SessionDep,
    voucher_status: VoucherStatus | None = Query(default=None, alias="status"),
    client_id: uuid.UUID | None = Query(default=None, description="Bought or received"),
    q: str | None = Query(default=None, description="Code or a name on it"),
    start: dt.date | None = Query(default=None, alias="from", description="Sold on or after"),
    end: dt.date | None = Query(default=None, alias="to", description="Sold on or before"),
) -> list[VoucherRead]:
    """Newest first."""
    query = select(Voucher).order_by(Voucher.sold_on.desc(), Voucher.created_at.desc())
    if voucher_status is not None:
        query = query.where(Voucher.status == voucher_status)
    if client_id is not None:
        query = query.where(or_(Voucher.buyer_id == client_id, Voucher.recipient_id == client_id))
    if start is not None:
        query = query.where(Voucher.sold_on >= start)
    if end is not None:
        query = query.where(Voucher.sold_on <= end)
    reads = await voucher_service.voucher_reads(db, list((await db.execute(query)).scalars()))
    if q and q.strip():
        needle = q.strip().lower()
        reads = [
            r
            for r in reads
            if any(
                needle in (value or "").lower()
                for value in (r.code, r.buyer_name, r.recipient_name)
            )
        ]
    return reads


@router.post(
    "/vouchers",
    response_model=VoucherResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_voucher(
    payload: VoucherCreate, db: SessionDep, current_user: CurrentUser
) -> VoucherResult:
    """Sold, with its payment in the same request."""
    voucher, entry = await voucher_service.create(db, payload, current_user.id)
    warning = (
        await payments.overpaid(db, await payments.target(db, voucher_id=voucher.id))
        if entry is not None
        else None
    )
    return VoucherResult(
        voucher=await voucher_service.voucher_read(db, voucher),
        entry=payments.brief(entry),
        warning=warning,
    )


@router.get("/vouchers/{voucher_id}", response_model=VoucherRead)
async def read_voucher(voucher_id: uuid.UUID, db: SessionDep) -> VoucherRead:
    return await voucher_service.voucher_read(db, await voucher_service.get_voucher(db, voucher_id))


@router.patch("/vouchers/{voucher_id}", response_model=VoucherRead, dependencies=[MemberOnly])
async def update_voucher(
    voucher_id: uuid.UUID, payload: VoucherUpdate, db: SessionDep
) -> VoucherRead:
    voucher = await voucher_service.get_voucher(db, voucher_id)
    await voucher_service.update(db, voucher, payload.model_dump(exclude_unset=True))
    return await voucher_service.voucher_read(db, voucher)


@router.delete("/vouchers/{voucher_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_voucher(voucher_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    """A voucher written by mistake. Refused once paid or used."""
    voucher = await voucher_service.get_voucher(db, voucher_id)
    if await payments.lines_of(db, "voucher", voucher.id):
        raise studio_service.conflict("Money was paid for this voucher — delete the line first")
    if voucher.status == VoucherStatus.REDEEMED:
        raise studio_service.conflict(f"Voucher {voucher.code} is used — take it off first")
    await db.delete(voucher)
    return MessageResponse(message="Voucher deleted")


@router.post(
    "/vouchers/{voucher_id}/redeem", response_model=VoucherResult, dependencies=[MemberOnly]
)
async def redeem_voucher(
    voucher_id: uuid.UUID, payload: VoucherRedeem, db: SessionDep
) -> VoucherResult:
    """Used on a booking or a course block: it covers its value there, and
    no new money comes in."""
    voucher = await voucher_service.get_voucher(db, voucher_id)
    booking = (
        await studio_service.get_booking(db, payload.booking_id) if payload.booking_id else None
    )
    block = (
        await enrollment_service.get_enrollment(db, payload.enrollment_id)
        if payload.enrollment_id
        else None
    )
    warning = await voucher_service.redeem(
        db, voucher, booking=booking, enrollment=block, day=payload.date
    )
    return VoucherResult(voucher=await voucher_service.voucher_read(db, voucher), warning=warning)


@router.delete(
    "/vouchers/{voucher_id}/redeem", response_model=VoucherResult, dependencies=[MemberOnly]
)
async def unredeem_voucher(voucher_id: uuid.UUID, db: SessionDep) -> VoucherResult:
    """Not used after all: it is back to sold."""
    voucher = await voucher_service.get_voucher(db, voucher_id)
    await voucher_service.unredeem(db, voucher)
    return VoucherResult(voucher=await voucher_service.voucher_read(db, voucher))


# --- Sales points ---------------------------------------------------------------------


@router.get("/sales-points", response_model=list[SalesPointRead])
async def list_sales_points(db: SessionDep) -> list[SalesPointRead]:
    """The studio first (made on the first read), archived ones included."""
    await service.ensure_points(db)
    points = (
        await db.execute(select(SalesPoint).order_by(SalesPoint.sort_order, SalesPoint.name))
    ).scalars()
    return [SalesPointRead.model_validate(p) for p in points]


@router.post(
    "/sales-points",
    response_model=SalesPointRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_sales_point(payload: SalesPointCreate, db: SessionDep) -> SalesPointRead:
    await service.ensure_points(db)
    fields = payload.model_dump(exclude_none=True)
    fields.setdefault("kind", SalesPointKind.SHOP)
    if "sort_order" not in fields:
        fields["sort_order"] = (await db.scalar(select(func.max(SalesPoint.sort_order))) or 0) + 1
    point = SalesPoint(**fields)
    db.add(point)
    await db.flush()
    return SalesPointRead.model_validate(point)


@router.patch("/sales-points/{point_id}", response_model=SalesPointRead, dependencies=[MemberOnly])
async def update_sales_point(
    point_id: uuid.UUID, payload: SalesPointUpdate, db: SessionDep
) -> SalesPointRead:
    point = await service.get_point(db, point_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("name", "kind", "archived", "sort_order"))
    for field, value in updates.items():
        setattr(point, field, value)
    await db.flush()
    return SalesPointRead.model_validate(point)


@router.delete(
    "/sales-points/{point_id}", response_model=MessageResponse, dependencies=[MemberOnly]
)
async def delete_sales_point(point_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    point = await service.get_point(db, point_id)
    if await db.scalar(
        select(func.count()).select_from(Sale).where(Sale.sales_point_id == point_id)
    ):
        raise studio_service.conflict(f"{point.name} has sales — archive it instead")
    await db.delete(point)
    return MessageResponse(message="Sales point deleted")


# --- Products ------------------------------------------------------------------------


@router.get("/products", response_model=list[ProductRead])
async def list_products(db: SessionDep) -> list[ProductRead]:
    products = (
        await db.execute(select(Product).order_by(Product.sort_order, Product.name))
    ).scalars()
    return [ProductRead.model_validate(p) for p in products]


@router.post(
    "/products",
    response_model=ProductRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_product(payload: ProductCreate, db: SessionDep) -> ProductRead:
    fields = payload.model_dump(exclude_none=True)
    if "sort_order" not in fields:
        fields["sort_order"] = (await db.scalar(select(func.max(Product.sort_order))) or 0) + 1
    product = Product(**fields)
    db.add(product)
    await db.flush()
    return ProductRead.model_validate(product)


@router.patch("/products/{product_id}", response_model=ProductRead, dependencies=[MemberOnly])
async def update_product(
    product_id: uuid.UUID, payload: ProductUpdate, db: SessionDep
) -> ProductRead:
    product = await service.get_product(db, product_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("name", "currency", "archived", "sort_order"))
    for field, value in updates.items():
        setattr(product, field, value)
    await db.flush()
    return ProductRead.model_validate(product)


@router.delete("/products/{product_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_product(product_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    product = await service.get_product(db, product_id)
    if await db.scalar(select(func.count()).select_from(Sale).where(Sale.product_id == product_id)):
        raise studio_service.conflict(f"{product.name} was sold — archive it instead")
    await db.delete(product)
    return MessageResponse(message="Product deleted")


# --- Sales ---------------------------------------------------------------------------


@router.get("/sales", response_model=list[SaleRead])
async def list_sales(
    db: SessionDep,
    start: dt.date | None = Query(default=None, alias="from"),
    end: dt.date | None = Query(default=None, alias="to", description="Included"),
    kind: SaleKind | None = None,
    sales_point_id: uuid.UUID | None = None,
    client_id: uuid.UUID | None = None,
) -> list[SaleRead]:
    """Newest first."""
    query = select(Sale).order_by(Sale.date.desc(), Sale.created_at.desc())
    if start is not None:
        query = query.where(Sale.date >= start)
    if end is not None:
        query = query.where(Sale.date <= end)
    if kind is not None:
        query = query.where(Sale.kind == kind)
    if sales_point_id is not None:
        query = query.where(Sale.sales_point_id == sales_point_id)
    if client_id is not None:
        query = query.where(Sale.client_id == client_id)
    return await service.sale_reads(db, list((await db.execute(query)).scalars()))


@router.post(
    "/sales",
    response_model=SaleResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_sale(payload: SaleCreate, db: SessionDep, current_user: CurrentUser) -> SaleResult:
    """A sale with its payment in the same request."""
    sale, entry = await service.create(db, payload, current_user.id)
    warning = (
        await payments.overpaid(db, await payments.target(db, sale_id=sale.id))
        if entry is not None
        else None
    )
    return SaleResult(
        sale=await service.sale_read(db, sale), entry=payments.brief(entry), warning=warning
    )


@router.get("/sales/{sale_id}", response_model=SaleRead)
async def read_sale(sale_id: uuid.UUID, db: SessionDep) -> SaleRead:
    return await service.sale_read(db, await service.get_sale(db, sale_id))


@router.patch("/sales/{sale_id}", response_model=SaleRead, dependencies=[MemberOnly])
async def update_sale(sale_id: uuid.UUID, payload: SaleUpdate, db: SessionDep) -> SaleRead:
    """The total follows the quantity and the unit price."""
    sale = await service.get_sale(db, sale_id)
    updates = payload.model_dump(exclude_unset=True)
    no_empty(updates, ("description", "quantity", "unit_price", "date"))
    if updates.get("client_id") is not None:
        await client_service.get_client(db, updates["client_id"])
    if updates.get("sales_point_id") is not None:
        if sale.kind == SaleKind.SERVICE:
            raise unprocessable("A service is done in the studio — no sales point")
        await service.get_point(db, updates["sales_point_id"])
    for field, value in updates.items():
        setattr(sale, field, value)
    sale.total = sale.unit_price * sale.quantity
    await db.flush()
    return await service.sale_read(db, sale)


@router.delete("/sales/{sale_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_sale(sale_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    sale = await service.get_sale(db, sale_id)
    if await payments.lines_of(db, "sale", sale.id):
        raise studio_service.conflict("Money was paid for this sale — delete the line first")
    await db.delete(sale)
    return MessageResponse(message="Sale deleted")
