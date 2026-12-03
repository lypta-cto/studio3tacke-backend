"""Invoices mirrored from Fakturify, their link to Money, and the sync."""

import datetime as dt
import uuid
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_serializer

from app.models.money import EntryKind


class LinkedEntry(BaseModel):
    """The Money line an invoice covers, as much as the invoice page shows."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    date: dt.date
    kind: EntryKind
    amount: Decimal
    currency: str
    counterparty: str | None
    note: str | None
    needs_invoice: bool

    @field_serializer("amount")
    def _number(self, value: Decimal) -> float:
        return float(value)


class InvoiceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    fakturify_id: str
    number: str
    invoice_type: str | None
    status: str | None
    issue_date: dt.date | None
    due_date: dt.date | None
    paid_date: dt.date | None
    client_name: str | None
    client_pib: str | None
    client_mb: str | None
    total: Decimal
    currency: str
    pdf_available: bool
    synced_at: dt.datetime
    money_entry_id: uuid.UUID | None
    money_entry: LinkedEntry | None

    @field_serializer("total")
    def _number(self, value: Decimal) -> float:
        return float(value)


class InvoiceDetail(InvoiceRead):
    """One invoice, with everything Fakturify sent for it."""

    raw: dict


class InvoiceUpdate(BaseModel):
    """Only the link is ours to change; the invoice itself is Fakturify's.
    `null` unlinks."""

    money_entry_id: uuid.UUID | None


class MatchRead(BaseModel):
    """A Money income line that may be the one this invoice covers."""

    entry: LinkedEntry
    score: int
    reasons: list[str]


class InvoiceLink(BaseModel):
    """For the Money ledger: which of the month's lines have an invoice."""

    money_entry_id: uuid.UUID
    invoice_id: uuid.UUID
    number: str
    status: str | None


class SyncResult(BaseModel):
    fetched: int
    new: int
    updated: int
    unchanged: int
    # Here from an earlier sync, no longer in Fakturify's list: kept (a link
    # may hang off it), only counted
    missing: int
    synced_at: dt.datetime


class FakturifyStatus(BaseModel):
    # The server has a key and a way to find her account
    configured: bool
    # What is missing, in words, when not configured
    missing: list[str]
    # Her account was found in Fakturify (None: not checked — not configured)
    account_found: bool | None
    account_pib: str | None
    # Why the check failed, when it did
    error: str | None
    invoice_count: int
    last_synced_at: dt.datetime | None
