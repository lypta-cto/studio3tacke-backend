"""Importing every model here is what makes Alembic autogenerate see them."""

from app.models.base import Base
from app.models.invoice import FakturifyInvoice
from app.models.money import MoneyAccount, MoneyCategory, MoneyCount, MoneyEntry
from app.models.refresh_token import RefreshToken
from app.models.sales import Product, Sale, SalesPoint, Voucher
from app.models.studio import (
    Booking,
    BookingAttendee,
    BookingMove,
    ClassSession,
    Client,
    Enrollment,
    EnrollmentMember,
    Program,
)
from app.models.team import TeamMember, session_team
from app.models.user import Role, User
from app.models.workspace import Workspace

__all__ = [
    "Base",
    "Booking",
    "BookingAttendee",
    "BookingMove",
    "ClassSession",
    "Client",
    "Enrollment",
    "EnrollmentMember",
    "FakturifyInvoice",
    "MoneyAccount",
    "MoneyCategory",
    "MoneyCount",
    "MoneyEntry",
    "Product",
    "Program",
    "RefreshToken",
    "Role",
    "Sale",
    "SalesPoint",
    "TeamMember",
    "User",
    "Voucher",
    "Workspace",
    "session_team",
]
