"""
Invoices — Milica's Fakturify invoices mirrored here, and linked to the Money
income lines they cover.

- **Her account** is found once by the PIB on its company profile
  (`FAKTURIFY_ACCOUNT_PIB`), the way the CTO app finds Lypta's: among
  Fakturify's accounts the ones with that PIB, and of those the one that
  actually issues invoices (test sign-ups share a PIB). Or it is simply
  configured (`FAKTURIFY_ACCOUNT_ID`), which skips the listing.
- **A sync** reads every invoice of that account and upserts it by
  Fakturify's id: new, updated (anything Fakturify reports changed), or
  unchanged. Nothing is ever deleted here — an invoice that left
  Fakturify's list is only counted, since a link may hang off it.
- **Matches** for linking: her income lines in the invoice's currency, near
  its date, with the same amount or the client's name in the counterparty.
  The CTO app's matcher, cut down to what a studio needs.
"""

import datetime as dt
import re
import unicodedata
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.base import utcnow
from app.models.invoice import FakturifyInvoice
from app.models.money import EntryKind, MoneyEntry
from app.schemas.invoice import LinkedEntry, MatchRead, SyncResult
from app.services import fakturify

# Asked of Fakturify on every sync: everything since this day. (Its
# invoices route takes `since`; asking from long before the studio opened
# means no invoice is ever outside the window.)
SYNC_SINCE = "2020-01-01"


def not_connected() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="Fakturify isn't connected: the server needs FAKTURIFY_ADMIN_KEY and "
        "FAKTURIFY_ACCOUNT_PIB (or FAKTURIFY_ACCOUNT_ID).",
    )


def missing_settings() -> list[str]:
    missing = []
    if not settings.FAKTURIFY_ADMIN_KEY:
        missing.append("FAKTURIFY_ADMIN_KEY")
    if not (settings.FAKTURIFY_ACCOUNT_ID or settings.FAKTURIFY_ACCOUNT_PIB):
        missing.append("FAKTURIFY_ACCOUNT_PIB or FAKTURIFY_ACCOUNT_ID")
    return missing


def require_connected() -> None:
    if not settings.fakturify_configured:
        raise not_connected()


# --- Her account --------------------------------------------------------------


def _pib(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


async def account_id() -> str:
    require_connected()
    known = fakturify.scoped_account()
    if known:
        return known

    pib = _pib(settings.FAKTURIFY_ACCOUNT_PIB)
    hers = [
        account
        for account in await fakturify.list_accounts()
        if _pib(account.get("agency_pib")) == pib and account.get("user_id")
    ]
    if not hers:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No Fakturify account has the PIB {settings.FAKTURIFY_ACCOUNT_PIB}.",
        )
    # Test sign-ups with the same PIB exist; the real one issues invoices
    found = max(hers, key=lambda account: account.get("invoice_count") or 0)["user_id"]
    fakturify.remember_account(str(found))
    return str(found)


# --- From Fakturify's shape to ours -------------------------------------------


def _day(value: Any) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _money(value: Any) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


def _text(value: Any, length: int) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text[:length] or None


def fields_of(invoice: dict) -> dict[str, Any]:
    """The columns an invoice from `/accounts/{id}/invoices` fills.

    Fakturify sends (as the CTO app reads it): `id`, `number`, `type`,
    `status`, `date`, `currency`, `amount`, `client`, `paid_on`. The due
    date, the client's PIB/MB and a PDF flag are taken when present under
    the names below; everything is kept in `raw` either way.
    """
    return {
        "number": _text(invoice.get("number"), 60) or str(invoice["id"])[:60],
        "invoice_type": _text(invoice.get("type"), 30),
        "status": _text(invoice.get("status"), 30),
        "issue_date": _day(invoice.get("date")),
        "due_date": _day(invoice.get("due_date")),
        "paid_date": _day(invoice.get("paid_on")),
        "client_name": _text(invoice.get("client"), 255),
        "client_pib": _text(invoice.get("client_pib"), 20),
        "client_mb": _text(invoice.get("client_mb"), 20),
        "total": _money(invoice.get("amount")),
        "currency": (_text(invoice.get("currency"), 3) or "RSD").upper(),
        "pdf_available": bool(invoice.get("pdf_available", True)),
        "raw": invoice,
    }


async def sync(session: AsyncSession) -> SyncResult:
    account = await account_id()
    invoices = [
        invoice
        for invoice in await fakturify.list_invoices(account, since=SYNC_SINCE)
        if invoice.get("id") is not None
    ]

    existing = {
        row.fakturify_id: row for row in (await session.execute(select(FakturifyInvoice))).scalars()
    }
    now = utcnow()
    new = updated = unchanged = 0
    seen: set[str] = set()

    for invoice in invoices:
        fakturify_id = str(invoice["id"])
        if fakturify_id in seen:
            continue
        seen.add(fakturify_id)
        fields = fields_of(invoice)
        row = existing.get(fakturify_id)
        if row is None:
            session.add(FakturifyInvoice(fakturify_id=fakturify_id, synced_at=now, **fields))
            new += 1
            continue
        changed = {name: value for name, value in fields.items() if getattr(row, name) != value}
        for name, value in changed.items():
            setattr(row, name, value)
        row.synced_at = now
        if changed:
            updated += 1
        else:
            unchanged += 1

    await session.flush()
    return SyncResult(
        fetched=len(seen),
        new=new,
        updated=updated,
        unchanged=unchanged,
        missing=len(set(existing) - seen),
        synced_at=now,
    )


async def last_synced_at(session: AsyncSession) -> dt.datetime | None:
    return await session.scalar(select(func.max(FakturifyInvoice.synced_at)))


# --- Reading and linking ------------------------------------------------------


async def get_invoice(session: AsyncSession, invoice_id: uuid.UUID) -> FakturifyInvoice:
    invoice = await session.get(FakturifyInvoice, invoice_id)
    if invoice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return invoice


async def income_entry(session: AsyncSession, entry_id: uuid.UUID) -> MoneyEntry:
    entry = await session.get(MoneyEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Money line not found")
    if entry.kind != EntryKind.INCOME:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="An invoice can only be linked to money that came in",
        )
    return entry


# --- Matches ------------------------------------------------------------------

# Paid a little before the invoice (issued on receipt) or long after it
EARLIEST = dt.timedelta(days=14)
LATEST = dt.timedelta(days=120)

SAME_AMOUNT = 60
SAME_CLIENT = 40
MARKED_PAID = 20
NEEDS_INVOICE = 10

# Words many company names share; a match on them alone means nothing
GENERIC = {
    "BEOGRAD",
    "COMPANY",
    "DOO",
    "DRUSTVO",
    "GROUP",
    "NOVI",
    "PREDUZECE",
    "PREDUZETNIK",
    "SRBIJA",
    "STUDIO",
}


def _ascii(text: str | None) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().upper()


def name_tokens(name: str | None) -> set[str]:
    """The words that tell a name apart: "Yettel d.o.o. Beograd" → {YETTEL}."""
    return {
        word
        for word in re.findall(r"[A-Z0-9]+", _ascii(name))
        if len(word) >= 3 and word not in GENERIC and not word.isdigit()
    }


def score(invoice: FakturifyInvoice, entry: MoneyEntry) -> tuple[int, list[str]] | None:
    points, reasons = 0, []
    same_amount = abs(entry.amount - invoice.total) <= Decimal("0.01")
    said = " ".join(filter(None, (entry.counterparty, entry.note)))
    same_client = bool(name_tokens(invoice.client_name) & name_tokens(said))
    # The amount alone or the name alone may do; neither is no match
    if not (same_amount or same_client):
        return None
    if same_amount:
        points += SAME_AMOUNT
        reasons.append("same amount")
    if same_client:
        points += SAME_CLIENT
        reasons.append("client's name")
    if invoice.paid_date and abs((invoice.paid_date - entry.date).days) <= 3:
        points += MARKED_PAID
        reasons.append("marked paid that day")
    if entry.needs_invoice:
        points += NEEDS_INVOICE
        reasons.append("needs an invoice")
    return points, reasons


async def matches(
    session: AsyncSession, invoice: FakturifyInvoice, limit: int = 10
) -> list[MatchRead]:
    """Income lines that may be this invoice's, likeliest first. Lines
    already linked to another invoice are left out."""
    anchor = invoice.issue_date or invoice.paid_date or invoice.synced_at.date()
    linked_elsewhere = select(FakturifyInvoice.money_entry_id).where(
        FakturifyInvoice.money_entry_id.is_not(None), FakturifyInvoice.id != invoice.id
    )
    result = await session.execute(
        select(MoneyEntry).where(
            MoneyEntry.kind == EntryKind.INCOME,
            MoneyEntry.currency == invoice.currency,
            MoneyEntry.date >= anchor - EARLIEST,
            MoneyEntry.date <= anchor + LATEST,
            MoneyEntry.id.not_in(linked_elsewhere),
        )
    )
    expected = invoice.paid_date or anchor
    found = []
    for entry in result.scalars():
        scored = score(invoice, entry)
        if scored is None:
            continue
        points, reasons = scored
        distance = abs((entry.date - expected).days)
        found.append((points, -distance, entry, reasons))
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [
        MatchRead(entry=LinkedEntry.model_validate(entry), score=points, reasons=reasons)
        for points, _, entry, reasons in found[:limit]
    ]
