"""
Sales — a piece sold (in the studio, or at another sales point that sells
her work) or a one-off service (kiln firing for someone). The sale stores
what it sold for; its payments are Money lines pointing at it. A shop's
commission comes later.
"""

import uuid

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import MoneyEntry
from app.models.sales import Product, Sale, SaleKind, SalesPoint, SalesPointKind
from app.models.studio import Client, Program, ProgramKind
from app.schemas.sales import SaleCreate, SaleRead
from app.schemas.studio import EntryBrief
from app.services import clients as client_service
from app.services import payments
from app.services.money import unprocessable

STUDIO_POINT = "Studio"


def not_found(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found")


async def ensure_points(db: AsyncSession) -> None:
    """The studio itself is the first sales point, made on first read."""
    if await db.scalar(select(func.count()).select_from(SalesPoint)):
        return
    db.add(SalesPoint(name=STUDIO_POINT, kind=SalesPointKind.STUDIO, sort_order=0))
    await db.flush()


async def studio_point(db: AsyncSession) -> SalesPoint | None:
    await ensure_points(db)
    return await db.scalar(
        select(SalesPoint)
        .where(SalesPoint.kind == SalesPointKind.STUDIO, SalesPoint.archived.is_(False))
        .order_by(SalesPoint.sort_order)
        .limit(1)
    )


async def get_point(db: AsyncSession, point_id: uuid.UUID) -> SalesPoint:
    point = await db.get(SalesPoint, point_id)
    if point is None:
        raise not_found("Sales point")
    return point


async def get_product(db: AsyncSession, product_id: uuid.UUID) -> Product:
    product = await db.get(Product, product_id)
    if product is None:
        raise not_found("Product")
    return product


async def get_sale(db: AsyncSession, sale_id: uuid.UUID) -> Sale:
    sale = await db.get(Sale, sale_id)
    if sale is None:
        raise not_found("Sale")
    return sale


async def create(
    db: AsyncSession, payload: SaleCreate, user_id: uuid.UUID | None
) -> tuple[Sale, MoneyEntry | None]:
    """A product: from the catalogue or free text, at the studio unless
    another sales point is named, at the product's price unless another. A
    service: a program of kind `service`, at its price unless another."""
    product = program = point = None
    if payload.kind == SaleKind.PRODUCT:
        if payload.program_id is not None:
            raise unprocessable("A product sale names a product, not a program")
        if payload.product_id is not None:
            product = await get_product(db, payload.product_id)
            if product.archived:
                raise unprocessable(f"{product.name} is archived")
        point = (
            await get_point(db, payload.sales_point_id)
            if payload.sales_point_id is not None
            else await studio_point(db)
        )
        if point is not None and point.archived:
            raise unprocessable(f"{point.name} is archived")
        description = payload.description or (product.name if product else None)
        unit_price = (
            payload.unit_price
            if payload.unit_price is not None
            else (product.price if product else None)
        )
        currency = payload.currency or (product.currency if product else "RSD")
    else:
        if payload.product_id is not None or payload.sales_point_id is not None:
            raise unprocessable("A service is done in the studio — no product or sales point")
        if payload.program_id is not None:
            program = await db.get(Program, payload.program_id)
            if program is None:
                raise not_found("Program")
            if program.kind != ProgramKind.SERVICE:
                raise unprocessable(f"{program.name} is not a service")
        description = payload.description or (program.name if program else None)
        unit_price = (
            payload.unit_price
            if payload.unit_price is not None
            else (program.price if program else None)
        )
        currency = payload.currency or (program.currency if program else "RSD")

    if not description:
        raise unprocessable("Say what was sold")
    if unit_price is None:
        raise unprocessable("Give the price it sold for")

    client = (
        await client_service.resolve(db, payload.client, "who bought it")
        if payload.client is not None and (payload.client.client_id or payload.client.name)
        else None
    )
    sale = Sale(
        date=payload.date or clock.today(),
        kind=payload.kind,
        product_id=product.id if product else None,
        program_id=program.id if program else None,
        description=description,
        quantity=payload.quantity,
        unit_price=unit_price,
        total=unit_price * payload.quantity,
        currency=currency,
        client_id=client.id if client else None,
        sales_point_id=point.id if point else None,
        note=payload.note,
        created_by_id=user_id,
    )
    db.add(sale)
    await db.flush()

    entry = None
    if payload.payment is not None:
        found = await payments.target(db, sale_id=sale.id)
        entry = await payments.record_payment(
            db, found, payload.payment, user_id, default_date=sale.date
        )
    return sale, entry


async def sale_reads(db: AsyncSession, sales: list[Sale]) -> list[SaleRead]:
    if not sales:
        return []
    ids = [s.id for s in sales]
    clients = {
        c.id: c.name
        for c in (
            await db.execute(
                select(Client).where(Client.id.in_({s.client_id for s in sales if s.client_id}))
            )
        ).scalars()
    }
    points = {
        p.id: p.name
        for p in (
            await db.execute(
                select(SalesPoint).where(
                    SalesPoint.id.in_({s.sales_point_id for s in sales if s.sales_point_id})
                )
            )
        ).scalars()
    }
    sums = await payments.sums_for(db, "sale", ids)
    lines = await payments.entries_for(db, "sale", ids)
    return [
        SaleRead(
            id=s.id,
            date=s.date,
            kind=s.kind,
            product_id=s.product_id,
            program_id=s.program_id,
            description=s.description,
            quantity=s.quantity,
            unit_price=float(s.unit_price),
            total=float(s.total),
            currency=s.currency,
            client_id=s.client_id,
            client_name=clients.get(s.client_id) if s.client_id else None,
            sales_point_id=s.sales_point_id,
            sales_point_name=points.get(s.sales_point_id) if s.sales_point_id else None,
            payment=payments.state(s.total, s.currency, sums.get(s.id)),
            payments=[EntryBrief.model_validate(e) for e in lines.get(s.id, [])],
            note=s.note,
            created_at=s.created_at,
        )
        for s in sales
    ]


async def sale_read(db: AsyncSession, sale: Sale) -> SaleRead:
    [read] = await sale_reads(db, [sale])
    return read
