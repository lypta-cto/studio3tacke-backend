"""
Money — the studio's cash book: accounts (the cash jar, the bank account, a
wallet), categories (Workshop, Rent, Ads… — expenses in groups) and entries,
plus the month's and the year's sums (per book: the studio's unless asked),
the balance on a day, and counts of an account (the jar).

Shaped like the users router. Reading needs a session, writing `member`,
deleting an account or a category `admin` (and only while nothing uses it —
archiving is the normal way out). The rules an entry follows and every sum
live in `app/services/money.py`.
"""

import datetime as dt
import re
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select

from app.api.deps import AdminOnly, CurrentUser, MemberOnly, SessionDep, get_current_user
from app.core import clock
from app.models.money import (
    Book,
    Direction,
    EntryKind,
    ExpenseGroup,
    MoneyAccount,
    MoneyCategory,
    MoneyCount,
    MoneyEntry,
)
from app.schemas.auth import MessageResponse
from app.schemas.money import (
    AccountCreate,
    AccountRead,
    AccountUpdate,
    Balance,
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    CountCreate,
    Counterparty,
    CountRead,
    EntryCreate,
    EntryRead,
    EntryUpdate,
    MonthSummary,
    YearSummary,
)
from app.services import money as service
from app.services import payments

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
    if "currency" in updates and updates["currency"] != account.currency:
        used = await service.entries_using_account(session, account_id)
        if used:
            raise service.unprocessable(
                f"{account.name} has {_entries(used)} in {account.currency} — "
                "its currency stays; open a new account for the other one"
            )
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
    if payload.direction == Direction.INCOME and payload.group is not None:
        raise service.unprocessable("Only expense categories have a group")
    if payload.direction == Direction.EXPENSE:
        fields.setdefault("group", ExpenseGroup.OTHER)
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
    # A group belongs to an expense category: cleared on income, `other`
    # when a category becomes an expense without one
    if direction == Direction.INCOME:
        if updates.get("group") is not None:
            raise service.unprocessable("Only expense categories have a group")
        updates["group"] = None
    elif updates.get("group", category.group) is None:
        updates["group"] = ExpenseGroup.OTHER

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
    book: Literal["studio", "radnja", "all"] = Query(
        default="studio", description="That book's lines and every transfer; `all` for both"
    ),
    client_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = Query(default=None, description="Costs of that session"),
    team_member_id: uuid.UUID | None = None,
    group: ExpenseGroup | None = Query(
        default=None, description="Lines in that expense group's categories"
    ),
    adjustments_only: bool | None = Query(
        default=None,
        description="true: only count differences; false: none of them (what income and "
        "expense add up); left out: both",
    ),
    limit: int = Query(default=1000, ge=1, le=5000),
) -> list[EntryRead]:
    """Newest first: the line just typed is the one on top. Every number on
    the Money page has a filter here that lists the lines it adds up."""
    start = end = None
    if month is not None:
        start, end = service.parse_month(_month(month))
    filters = service.entry_filters(
        start,
        end,
        account_id,
        category_id,
        kind,
        q,
        book=None if book == "all" else Book(book),
        client_id=client_id,
        session_id=session_id,
        team_member_id=team_member_id,
        group=group,
        adjustments=adjustments_only,
    )
    result = await session.execute(
        select(MoneyEntry)
        .where(*filters)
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
    return await _read_with_warning(session, entry)


async def _read_with_warning(session: SessionDep, entry: MoneyEntry) -> EntryRead:
    """A payment that takes a booking (block, voucher, sale) past its price
    is kept — tips, a round number — and said."""
    read = EntryRead.model_validate(entry)
    links = {name: getattr(entry, name) for name in service.PAYMENT_LINKS}
    if entry.kind == EntryKind.INCOME and any(links.values()):
        found = await payments.target(session, **links)
        read.warning = await payments.overpaid(session, found)
    return read


@router.get("/entries/{entry_id}", response_model=EntryRead)
async def read_entry(entry_id: uuid.UUID, session: SessionDep) -> EntryRead:
    return EntryRead.model_validate(await service.get_entry(session, entry_id))


@router.patch("/entries/{entry_id}", response_model=EntryRead, dependencies=[MemberOnly])
async def update_entry(entry_id: uuid.UUID, payload: EntryUpdate, session: SessionDep) -> EntryRead:
    entry = await service.get_entry(session, entry_id)
    updates = payload.model_dump(exclude_unset=True)
    _no_empty(
        updates, ("date", "kind", "amount", "currency", "account_id", "needs_invoice", "book")
    )
    if entry.count_id is not None:
        # The count decides what this line is; she only explains it
        changed = [
            field
            for field, value in updates.items()
            if field not in service.COUNT_LINE_EDITABLE and value != getattr(entry, field)
        ]
        if changed:
            raise service.unprocessable(
                "This line is a count's difference — change its category or note to "
                "explain it, or delete the count to undo it"
            )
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
    return await _read_with_warning(session, entry)


@router.delete("/entries/{entry_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_entry(entry_id: uuid.UUID, session: SessionDep) -> MessageResponse:
    entry = await service.get_entry(session, entry_id)
    if entry.count_id is not None:
        raise service.unprocessable(
            "This line is a count's difference — delete the count to remove it"
        )
    await session.delete(entry)
    return MessageResponse(message="Entry deleted")


# --- Sums and helpers -------------------------------------------------------


@router.get("/summary", response_model=MonthSummary)
async def read_summary(
    session: SessionDep,
    month: str | None = Query(default=None, description="YYYY-MM; this month when left out"),
    book: Book = Book.STUDIO,
) -> MonthSummary:
    return await service.month_summary(session, _month(month), book)


@router.get("/summary/year", response_model=YearSummary)
async def read_year(
    session: SessionDep,
    year: int | None = Query(default=None, ge=2000, le=2100),
    book: Book = Book.STUDIO,
) -> YearSummary:
    return await service.year_summary(session, year or clock.today().year, book)


@router.get("/balance", response_model=Balance)
async def read_balance(
    session: SessionDep,
    date: dt.date | None = Query(default=None, description="End of this day; today when left out"),
) -> Balance:
    """The first thing she wants: what is in cash, in the bank, and in all."""
    return await service.balance(session, date or clock.today())


# --- Counts -------------------------------------------------------------------


@router.get("/counts", response_model=list[CountRead])
async def list_counts(
    session: SessionDep,
    account_id: uuid.UUID | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[CountRead]:
    """Newest first."""
    query = select(MoneyCount).order_by(MoneyCount.date.desc(), MoneyCount.created_at.desc())
    if account_id is not None:
        query = query.where(MoneyCount.account_id == account_id)
    counts = (await session.execute(query.limit(limit))).scalars()
    return [await service.count_read(session, count) for count in counts]


@router.post(
    "/counts",
    response_model=CountRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_count(
    payload: CountCreate, session: SessionDep, current_user: CurrentUser
) -> CountRead:
    """ "Counted 74 000 in the jar": compares with what the book expected at
    the end of that day and writes the difference as an adjustment line."""
    account = await service.get_account(session, payload.account_id)
    count = await service.record_count(
        session,
        account,
        payload.date or clock.today(),
        payload.currency or account.currency,
        payload.counted,
        payload.note,
        current_user.id,
    )
    return await service.count_read(session, count)


@router.delete("/counts/{count_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_count(count_id: uuid.UUID, session: SessionDep) -> MessageResponse:
    """The count and its adjustment line go together."""
    count = await session.get(MoneyCount, count_id)
    if count is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Count not found")
    for entry in (
        await session.execute(select(MoneyEntry).where(MoneyEntry.count_id == count_id))
    ).scalars():
        await session.delete(entry)
    await session.flush()
    await session.delete(count)
    await session.flush()
    # The counts after it compare with a different past now
    await service.recount(session, count.account_id)
    return MessageResponse(message="Count deleted")


@router.get("/counterparties", response_model=list[Counterparty])
async def list_counterparties(
    session: SessionDep,
    q: str | None = None,
    limit: int = Query(default=15, ge=1, le=100),
) -> list[Counterparty]:
    """Names typed before, for the counterparty field's suggestions."""
    return await service.counterparties(session, q, limit)
