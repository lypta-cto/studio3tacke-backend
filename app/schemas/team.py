"""Team — Milica, Tijana, Stefan: who ran a session and who a payout went to."""

import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.money import CurrencyAmount


class TeamFields(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    active: bool | None = None
    color: str | None = Field(default=None, max_length=30)
    sort_order: int | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None


class TeamCreate(TeamFields):
    name: str = Field(min_length=1, max_length=120)


class TeamUpdate(TeamFields):
    """A PATCH changes only what it names; `active: false` archives."""


class TeamBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    color: str | None


class TeamRead(TeamBrief):
    active: bool
    sort_order: int
    # With `?month=`: sessions they ran that month (not cancelled) and what
    # was paid out to them (the studio's book)
    sessions: int | None = None
    payouts: list[CurrencyAmount] | None = None
