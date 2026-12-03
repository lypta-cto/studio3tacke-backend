"""
Money — the studio's cash book: accounts (the cash jar, the bank account),
categories (Workshop, Rent, Ads…) and entries, plus the month's and the
year's sums.

Shaped like the users router. Reading needs a session, writing `member`,
deleting an account or a category `admin` (and only while nothing uses it —
archiving is the normal way out). The rules an entry follows and every sum
live in `app/services/money.py`.
"""

import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select

from app.api.deps import AdminOnly, CurrentUser, MemberOnly, SessionDep, get_current_user
from app.core import clock
from app.models.money import Direction, EntryKind, MoneyAccount, MoneyCategory, MoneyEntry
from app.schemas.auth import MessageResponse
from app.schemas.money import (
    AccountCreate,
    AccountRead,
    AccountUpdate,
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    Counterparty,
    EntryCreate,
    EntryRead,
    EntryUpdate,
    MonthSummary,
    YearSummary,
)
from app.services import money as service

router = APIRouter(
    prefix="/money",
    tags=["money"],
    dependencies=[Depends(get_current_user)],
)

MONTH = re.compile(r"^\d{4}-\d{2}$")


def _month(value: str | None) -> str:
    """Given as YYYY-MM, or this month in Belgrade."""
    if value is None:
        return service.month_key(clock.today())
    if not MONTH.match(value):
        raise service.unprocessable("A month is written YYYY-MM")
    return value


def _entries(count: int) -> str:
    return f"{count} entry" if count == 1 else f"{count} entries"


def _no_empty(updates: dict, fields: tuple[str, ...]) -> None:
    """A PATCH may leave a field out, but not blank one that must hold something."""
    for field in fields:
        if field in updates and updates[field] is None:
            raise service.unprocessable(f"{field.replace('_', ' ').capitalize()} cannot be empty")


# --- Accounts ---------------------------------------------------------------


@router.get("/accounts", response_model=list[AccountRead])
async def list_accounts(session: SessionDep) -> list[AccountRead]:
    """Every account, archived ones included — the page decides what to show."""
    await service.ensure_accounts(session)
    result = await session.execute(
        select(MoneyAccount).order_by(MoneyAccount.sort_order, MoneyAccount.name)
    )
    return [AccountRead.model_validate(account) for account in result.scalars()]


@router.post(
    "/accounts",
    response_model=AccountRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_account(payload: AccountCreate, session: SessionDep) -> AccountRead:
    fields = payload.model_dump(exclude_none=True)
    fields.setdefault("opening_date", clock.today())
    if "sort_order" not in fields:
        last = await session.scalar(
            select(MoneyAccount.sort_order).order_by(MoneyAccount.sort_order.desc()).limit(1)
        )
        fields["sort_order"] = (last or 0) + 1
    account = MoneyAccount(**fields)
    session.add(account)
    await session.flush()
    return AccountRead.model_validate(account)


@router.patch("/accounts/{account_id}", response_model=AccountRead, dependencies=[MemberOnly])
async def update_account(
    account_id: uuid.UUID, payload: AccountUpdate, session: SessionDep
) -> AccountRead:
    account = await service.get_account(session, account_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(updates, ("name", "kind", "currency", "opening_balance", "opening_date", "archived"))
    # Checked before anything changes, so a refusal leaves nothing half-set
    if "opening_date" in updates:
        await service.check_opening_date(session, account, updates["opening_date"])
    for field, value in updates.items():
        setattr(account, field, value)
    await session.flush()
    return AccountRead.model_validate(account)


@router.delete("/accounts/{account_id}", response_model=MessageResponse, dependencies=[AdminOnly])
async def delete_account(account_id: uuid.UUID, session: SessionDep) -> MessageResponse:
    account = await service.get_account(session, account_id)
    used = await service.entries_using_account(session, account_id)
    if used:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{account.name} is used by {_entries(used)} — archive it instead",
        )
    await session.delete(account)
    return MessageResponse(message="Account deleted")


# --- Categories -------------------------------------------------------------


@router.get("/categories", response_model=list[CategoryRead])
async def list_categories(
    session: SessionDep, direction: Direction | None = None
) -> list[CategoryRead]:
    """Income first, then expenses, each in its own order. Archived ones
    included — old entries still name them."""
    await service.ensure_categories(session)
    query = select(MoneyCategory).order_by(
        MoneyCategory.direction, MoneyCategory.sort_order, MoneyCategory.name
    )
    if direction is not None:
        query = query.where(MoneyCategory.direction == direction)
    result = await session.execute(query)
    return [CategoryRead.model_validate(category) for category in result.scalars()]


@router.post(
    "/categories",
    response_model=CategoryRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_category(payload: CategoryCreate, session: SessionDep) -> CategoryRead:
    await service.check_category_name(session, payload.name, payload.direction)
    fields = payload.model_dump(exclude_none=True)
    if "sort_order" not in fields:
        # New ones go to the end of their list
        last = await session.scalar(
            select(MoneyCategory.sort_order)
            .where(MoneyCategory.direction == payload.direction)
            .order_by(MoneyCategory.sort_order.desc())
            .limit(1)
        )
        fields["sort_order"] = (last or 0) + 1
    category = MoneyCategory(**fields)
    session.add(category)
    await session.flush()
    return CategoryRead.model_validate(category)


@router.patch("/categories/{category_id}", response_model=CategoryRead, dependencies=[MemberOnly])
async def update_category(
    category_id: uuid.UUID, payload: CategoryUpdate, session: SessionDep
) -> CategoryRead:
    category = await service.get_category(session, category_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(updates, ("name", "direction", "archived"))

    direction = updates.get("direction", category.direction)
    if direction != category.direction:
        used = await service.entries_using_category(session, category_id)
        if used:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"{category.name} is used by {_entries(used)} — "
                f"they would stop being {category.direction.value}",
            )
    if "name" in updates or "direction" in updates:
        await service.check_category_name(
            session, updates.get("name", category.name), direction, except_id=category.id
        )

    for field, value in updates.items():
        setattr(category, field, value)
    await session.flush()
    return CategoryRead.model_validate(category)


@router.delete(
    "/categories/{category_id}", response_model=MessageResponse, dependencies=[AdminOnly]
)
async def delete_category(category_id: uuid.UUID, session: SessionDep) -> MessageResponse:
    category = await service.get_category(session, category_id)
    used = await service.entries_using_category(session, category_id)
    if used:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{category.name} is used by {_entries(used)} — archive it instead",
        )
    await session.delete(category)
    return MessageResponse(message="Category deleted")


# --- Entries ----------------------------------------------------------------


@router.get("/entries", response_model=list[EntryRead])
async def list_entries(
    session: SessionDep,
    month: str | None = Query(default=None, description="YYYY-MM; all months when left out"),
    account_id: uuid.UUID | None = Query(default=None, description="From or to this account"),
    category_id: uuid.UUID | None = None,
    kind: EntryKind | None = None,
    q: str | None = Query(default=None, description="Matches counterparty or note"),
    limit: int = Query(default=1000, ge=1, le=5000),
) -> list[EntryRead]:
    """Newest first: the line just typed is the one on top."""
    start = end = None
    if month is not None:
        start, end = service.parse_month(_month(month))
    result = await session.execute(
        select(MoneyEntry)
        .where(*service.entry_filters(start, end, account_id, category_id, kind, q))
        .order_by(MoneyEntry.date.desc(), MoneyEntry.created_at.desc())
        .limit(limit)
    )
    return [EntryRead.model_validate(entry) for entry in result.scalars()]


@router.post(
    "/entries",
    response_model=EntryRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_entry(
    payload: EntryCreate, session: SessionDep, current_user: CurrentUser
) -> EntryRead:
    fields = payload.model_dump(exclude_none=True)
    fields.setdefault("date", clock.today())
    entry = MoneyEntry(**fields, created_by_id=current_user.id)
    # Not in the session until it passes, so a refused line leaves no trace
    await service.apply_rules(session, entry, set(fields), creating=True)
    session.add(entry)
    await session.flush()
    await session.refresh(entry)
    return EntryRead.model_validate(entry)


@router.get("/entries/{entry_id}", response_model=EntryRead)
async def read_entry(entry_id: uuid.UUID, session: SessionDep) -> EntryRead:
    return EntryRead.model_validate(await service.get_entry(session, entry_id))


@router.patch("/entries/{entry_id}", response_model=EntryRead, dependencies=[MemberOnly])
async def update_entry(entry_id: uuid.UUID, payload: EntryUpdate, session: SessionDep) -> EntryRead:
    entry = await service.get_entry(session, entry_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(updates, ("date", "kind", "amount", "currency", "account_id", "needs_invoice"))
    for field, value in updates.items():
        setattr(entry, field, value)
    # The rules run without autoflush; a refusal discards what was set
    try:
        await service.apply_rules(session, entry, set(updates))
    except HTTPException:
        session.expire(entry)
        raise
    await session.flush()
    await session.refresh(entry)
    return EntryRead.model_validate(entry)


@router.delete("/entries/{entry_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_entry(entry_id: uuid.UUID, session: SessionDep) -> MessageResponse:
    entry = await service.get_entry(session, entry_id)
    await session.delete(entry)
    return MessageResponse(message="Entry deleted")


# --- Sums and helpers -------------------------------------------------------


@router.get("/summary", response_model=MonthSummary)
async def read_summary(
    session: SessionDep,
    month: str | None = Query(default=None, description="YYYY-MM; this month when left out"),
) -> MonthSummary:
    return await service.month_summary(session, _month(month))


@router.get("/summary/year", response_model=YearSummary)
async def read_year(
    session: SessionDep,
    year: int | None = Query(default=None, ge=2000, le=2100),
) -> YearSummary:
    return await service.year_summary(session, year or clock.today().year)


@router.get("/counterparties", response_model=list[Counterparty])
async def list_counterparties(
    session: SessionDep,
    q: str | None = None,
    limit: int = Query(default=15, ge=1, le=100),
) -> list[Counterparty]:
    """Names typed before, for the counterparty field's suggestions."""
    return await service.counterparties(session, q, limit)
