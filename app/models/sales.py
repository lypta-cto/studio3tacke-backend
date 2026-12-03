"""
Sales — what the studio sells besides a seat on a session.

- A **gift voucher** ("vaučer"): someone writes on Instagram, pays, and
  gives it to someone. The money is income when the voucher is sold (a Money
  line pointing at it). When the recipient comes, it is **redeemed** on that
  booking (or course block): the seat is paid by the voucher, and no new
  money comes in. Sold → redeemed (→ expired, set by hand for now).
- A **sale**: a piece she made (a product — free text, or one from a small
  catalogue) sold in the studio or at another **sales point** (a shop that
  sells her work; prices differ per point), or a one-off **service** (kiln
  firing for someone — a program of kind `service`). Paid by Money lines
  pointing at it.

Workspace-wide rows: there is one studio, so no owner column.
"""

import datetime as dt
import enum
import uuid
from decimal import Decimal

from sqlalchemy import Boolean, Date, Enum, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin
from app.models.studio import Channel, ProgramKind


def _enum(enum_cls: type[enum.Enum], name: str) -> Enum:
    return Enum(enum_cls, name=name, values_callable=lambda cls: [m.value for m in cls])


class VoucherStatus(enum.StrEnum):
    SOLD = "sold"
    REDEEMED = "redeemed"
    EXPIRED = "expired"
    # The money went back in full: void, never redeemable
    REFUNDED = "refunded"


class SalesPointKind(enum.StrEnum):
    STUDIO = "studio"  # sold in the studio: all of it is hers
    SHOP = "shop"  # another shop that sells her work (its margin comes later)


class SaleKind(enum.StrEnum):
    PRODUCT = "product"
    SERVICE = "service"


class Voucher(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "studio_vouchers"

    # Written on the voucher: "V-2026-014" unless she gives her own
    code: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    buyer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    # Who it is for: a profile when she has one, a name otherwise
    recipient_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True
    )
    recipient_name: Mapped[str | None] = mapped_column(String(160))
    # What it is for: 99 % a workshop, sometimes a course — or one program
    program_kind: Mapped[ProgramKind | None] = mapped_column(
        _enum(ProgramKind, "studio_program_kind")
    )
    program_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_programs.id", ondelete="RESTRICT"), index=True
    )
    value: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    channel: Mapped[Channel | None] = mapped_column(_enum(Channel, "studio_channel"))
    sold_on: Mapped[dt.date] = mapped_column(Date, index=True, nullable=False)
    valid_until: Mapped[dt.date | None] = mapped_column(Date)

    status: Mapped[VoucherStatus] = mapped_column(
        _enum(VoucherStatus, "studio_voucher_status"),
        default=VoucherStatus.SOLD,
        nullable=False,
    )
    redeemed_on: Mapped[dt.date | None] = mapped_column(Date)
    # Where it was used: a booking's seat, or a course block
    redeemed_booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_bookings.id", ondelete="SET NULL"), index=True
    )
    redeemed_enrollment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_enrollments.id", ondelete="SET NULL"), index=True
    )
    note: Mapped[str | None] = mapped_column(Text)


class SalesPoint(UUIDMixin, TimestampMixin, Base):
    """Where a piece was sold: the studio (seeded), or a named shop."""

    __tablename__ = "studio_sales_points"

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[SalesPointKind] = mapped_column(
        _enum(SalesPointKind, "studio_sales_point_kind"),
        default=SalesPointKind.SHOP,
        nullable=False,
    )
    note: Mapped[str | None] = mapped_column(Text)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class Product(UUIDMixin, TimestampMixin, Base):
    """A small catalogue of what she sells: a mug, a plate. Optional — a sale
    can be free text."""

    __tablename__ = "studio_products"

    name: Mapped[str] = mapped_column(String(160), nullable=False)
    # The usual price in the studio; a sale stores what it sold for
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class Sale(UUIDMixin, TimestampMixin, Base):
    """A product sold (here or at a sales point) or a service done for
    someone. `total` = quantity × unit price, what it sold for."""

    __tablename__ = "studio_sales"

    date: Mapped[dt.date] = mapped_column(Date, index=True, nullable=False)
    kind: Mapped[SaleKind] = mapped_column(
        _enum(SaleKind, "studio_sale_kind"), default=SaleKind.PRODUCT, nullable=False
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_products.id", ondelete="RESTRICT"), index=True
    )
    # A service: the program of kind `service` it was ("Kiln firing")
    program_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_programs.id", ondelete="RESTRICT"), index=True
    )
    # What was sold, in her words: "Blue mug", "5 pieces fired"
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RSD", nullable=False)
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_clients.id", ondelete="RESTRICT"), index=True
    )
    sales_point_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("studio_sales_points.id", ondelete="RESTRICT"), index=True
    )
    note: Mapped[str | None] = mapped_column(Text)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
