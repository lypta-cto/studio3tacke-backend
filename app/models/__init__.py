"""Importing every model here is what makes Alembic autogenerate see them."""

from app.models.base import Base
from app.models.invoice import FakturifyInvoice
from app.models.money import MoneyAccount, MoneyCategory, MoneyEntry
from app.models.refresh_token import RefreshToken
from app.models.user import Role, User
from app.models.workspace import Workspace

__all__ = [
    "Base",
    "FakturifyInvoice",
    "MoneyAccount",
    "MoneyCategory",
    "MoneyEntry",
    "RefreshToken",
    "Role",
    "User",
    "Workspace",
]
