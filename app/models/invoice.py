"""
Invoices — a local mirror of the invoices Milica issues in Fakturify.

Fakturify stays the source of truth: the app never creates, changes or
cancels an invoice there. A sync (`POST /invoices/sync`) reads her account's
invoices and upserts them here by Fakturify's id, so the list can be
filtered, searched and — the reason this exists — linked to the Money income
line the invoice covers. The PDF is never stored; it is streamed from
Fakturify when opened.

Workspace-wide rows: one studio, one Fakturify account.
"""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDMixin
from app.models.money import MoneyEntry


class FakturifyInvoice(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "fakturify_invoices"

    fakturify_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    number: Mapped[str] = mapped_column(String(60), index=True, nullable=False)
    # As Fakturify reports them, not an enum here: type regular / proforma /
    # credit_note / correction; status draft / sent / paid / cancelled… A
    # value it adds tomorrow must not break a sync.
    invoice_type: Mapped[str | None] = mapped_column(String(30))
    status: Mapped[str | None] = mapped_column(String(30), index=True)

    issue_date: Mapped[dt.date | None] = mapped_column(Date, index=True)
    due_date: Mapped[dt.date | None] = mapped_column(Date)
    paid_date: Mapped[dt.date | None] = mapped_column(Date)

    client_name: Mapped[str | None] = mapped_column(String(255))
    client_pib: Mapped[str | None] = mapped_column(String(20))
    client_mb: Mapped[str | None] = mapped_column(String(20))

    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)

    pdf_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # The invoice exactly as Fakturify sent it, for fields not modelled yet
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # When a sync last saw it in Fakturify
    synced_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # The Money income line this invoice covers. SET NULL: deleting the line
    # unlinks the invoice, never deletes it.
    money_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("money_entries.id", ondelete="SET NULL"), index=True
    )
    money_entry: Mapped[MoneyEntry | None] = relationship(lazy="selectin")
