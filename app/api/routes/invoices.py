"""
Invoices — Milica's Fakturify invoices, mirrored and linked to Money.

Reading needs a session; syncing and linking need `member`. Only two routes
talk to Fakturify — the sync and the PDF — and they answer 501 while the
server has no Fakturify settings. The rest read the local mirror, so links
made earlier stay visible even then. The integration's state is
`GET /integrations/fakturify/status`.
"""

import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app.api.deps import MemberOnly, SessionDep, get_current_user
from app.core.config import settings
from app.models.invoice import FakturifyInvoice
from app.models.money import MoneyEntry
from app.schemas.invoice import (
    FakturifyStatus,
    InvoiceDetail,
    InvoiceLink,
    InvoiceRead,
    InvoiceUpdate,
    MatchRead,
    SyncResult,
)
from app.services import fakturify
from app.services import invoices as service
from app.services import money as money_service

router = APIRouter(
    prefix="/invoices",
    tags=["invoices"],
    dependencies=[Depends(get_current_user)],
)

integration_router = APIRouter(
    prefix="/integrations/fakturify",
    tags=["invoices"],
    dependencies=[Depends(get_current_user)],
)


@integration_router.get("/status", response_model=FakturifyStatus)
async def read_status(session: SessionDep) -> FakturifyStatus:
    """Connected? Her account found? When was the last sync? Never fails
    because Fakturify does — the reason comes back in `error`."""
    account_found: bool | None = None
    error: str | None = None
    if settings.fakturify_configured:
        try:
            await service.account_id()
            account_found = True
        except HTTPException as exc:
            account_found = False
            error = str(exc.detail)
    return FakturifyStatus(
        configured=settings.fakturify_configured,
        missing=service.missing_settings(),
        account_found=account_found,
        account_pib=settings.FAKTURIFY_ACCOUNT_PIB,
        error=error,
        invoice_count=await session.scalar(select(func.count(FakturifyInvoice.id))) or 0,
        last_synced_at=await service.last_synced_at(session),
    )


@router.post("/sync", response_model=SyncResult, dependencies=[MemberOnly])
async def sync_invoices(session: SessionDep) -> SyncResult:
    """Reads every invoice of her Fakturify account and upserts it here."""
    return await service.sync(session)


@router.get("", response_model=list[InvoiceRead])
async def list_invoices(
    session: SessionDep,
    year: int | None = Query(default=None, ge=2000, le=2100),
    month: int | None = Query(default=None, ge=1, le=12, description="With year"),
    invoice_status: str | None = Query(default=None, alias="status"),
    q: str | None = Query(default=None, description="Matches number or client"),
    linked: bool | None = Query(default=None, description="Linked to a Money line, or not"),
) -> list[InvoiceRead]:
    """Newest first, by issue date."""
    filters = []
    if year is not None:
        filters.append(extract("year", FakturifyInvoice.issue_date) == year)
        if month is not None:
            filters.append(extract("month", FakturifyInvoice.issue_date) == month)
    elif month is not None:
        raise money_service.unprocessable("A month needs a year")
    if invoice_status:
        filters.append(FakturifyInvoice.status == invoice_status)
    if q and q.strip():
        pattern = f"%{q.strip().lower()}%"
        filters.append(
            or_(
                func.lower(FakturifyInvoice.number).like(pattern),
                func.lower(FakturifyInvoice.client_name).like(pattern),
            )
        )
    if linked is True:
        filters.append(FakturifyInvoice.money_entry_id.is_not(None))
    elif linked is False:
        filters.append(FakturifyInvoice.money_entry_id.is_(None))

    result = await session.execute(
        select(FakturifyInvoice)
        .where(*filters)
        .order_by(
            FakturifyInvoice.issue_date.desc().nulls_last(),
            FakturifyInvoice.number.desc(),
        )
    )
    return [InvoiceRead.model_validate(invoice) for invoice in result.scalars()]


MONTH = re.compile(r"^\d{4}-\d{2}$")


@router.get("/links", response_model=list[InvoiceLink])
async def list_links(
    session: SessionDep,
    month: str = Query(description="YYYY-MM: the Money lines of this month"),
) -> list[InvoiceLink]:
    """For the Money ledger: the month's lines that have an invoice."""
    if not MONTH.match(month):
        raise money_service.unprocessable("A month is written YYYY-MM")
    start, end = money_service.parse_month(month)
    result = await session.execute(
        select(FakturifyInvoice)
        .join(MoneyEntry, MoneyEntry.id == FakturifyInvoice.money_entry_id)
        .where(MoneyEntry.date >= start, MoneyEntry.date < end)
        .order_by(FakturifyInvoice.number)
    )
    return [
        InvoiceLink(
            money_entry_id=invoice.money_entry_id,
            invoice_id=invoice.id,
            number=invoice.number,
            status=invoice.status,
        )
        for invoice in result.scalars()
    ]


@router.get("/{invoice_id}", response_model=InvoiceDetail)
async def read_invoice(invoice_id: uuid.UUID, session: SessionDep) -> InvoiceDetail:
    return InvoiceDetail.model_validate(await service.get_invoice(session, invoice_id))


async def _reload(session: AsyncSession, invoice: FakturifyInvoice) -> FakturifyInvoice:
    await session.flush()
    await session.refresh(invoice, ["money_entry"])
    return invoice


@router.patch("/{invoice_id}", response_model=InvoiceRead, dependencies=[MemberOnly])
async def update_invoice(
    invoice_id: uuid.UUID, payload: InvoiceUpdate, session: SessionDep
) -> InvoiceRead:
    """Link the invoice to the Money income line it covers, or unlink it."""
    invoice = await service.get_invoice(session, invoice_id)
    if payload.money_entry_id is not None:
        await service.income_entry(session, payload.money_entry_id)
    invoice.money_entry_id = payload.money_entry_id
    return InvoiceRead.model_validate(await _reload(session, invoice))


@router.get("/{invoice_id}/matches", response_model=list[MatchRead])
async def read_matches(invoice_id: uuid.UUID, session: SessionDep) -> list[MatchRead]:
    """Income lines that may be this invoice's, likeliest first."""
    return await service.matches(session, await service.get_invoice(session, invoice_id))


def _filename(invoice: FakturifyInvoice) -> str:
    client = re.sub(r"[^\w .-]+", "", (invoice.client_name or "").split(",")[0]).strip()[:60]
    number = re.sub(r"[^\w.-]+", "-", invoice.number)
    return f"Invoice {number} {client}".strip() + ".pdf"


@router.get("/{invoice_id}/pdf")
async def read_pdf(invoice_id: uuid.UUID, session: SessionDep) -> StreamingResponse:
    """The PDF Fakturify holds, streamed through — never stored here."""
    service.require_connected()
    invoice = await service.get_invoice(session, invoice_id)
    if not invoice.pdf_available:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This invoice has no PDF")
    account = await service.account_id()
    pdf = await fakturify.open_pdf(account, invoice.fakturify_id)
    # ASCII only in the header; the name is a convenience, not the record
    filename = _filename(invoice).encode("ascii", "ignore").decode()
    return StreamingResponse(
        pdf.chunks(),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
        background=BackgroundTask(pdf.close),
    )
