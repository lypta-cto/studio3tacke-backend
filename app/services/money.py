"""
Money — the rules an entry follows, the defaults the book starts with, and
the sums the Money page shows.

Kept out of the routers so the maths can be read (and tested) in one place.
Every sum is per currency; nothing is ever converted.
"""

import datetime as dt
import uuid
from collections import defaultdict
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.money import (
    AccountKind,
    Direction,
    EntryKind,
    MoneyAccount,
    MoneyCategory,
    MoneyEntry,
)
from app.schemas.money import (
    AccountMonth,
    CategoryMonth,
    Counterparty,
    CurrencyTotals,
    FlowTotals,
    InvoiceTotals,
    MonthSummary,
    YearMonth,
    YearSummary,
)

ZERO = Decimal(0)

# The month her notes start in — the seeded accounts open on it, at zero
BOOK_START = dt.date(2025, 7, 1)

DEFAULT_ACCOUNTS = [
    ("Cash jar", AccountKind.CASH),
    ("Bank account", AccountKind.BANK),
]

# (name, lucide icon, Tailwind colour) — from what her notes actually say
DEFAULT_CATEGORIES: dict[Direction, list[tuple[str, str, str]]] = {
    Direction.INCOME: [
        ("Workshop", "i-lucide-hand", "emerald"),
        ("Course", "i-lucide-graduation-cap", "teal"),
        ("Voucher", "i-lucide-ticket", "sky"),
        ("Birthday party", "i-lucide-cake", "pink"),
        ("Team building", "i-lucide-building-2", "indigo"),
        ("Product sale", "i-lucide-amphora", "amber"),
        ("Other income", "i-lucide-circle-plus", "neutral"),
    ],
    Direction.EXPENSE: [
        ("Rent", "i-lucide-house", "red"),
        ("Electricity & utilities", "i-lucide-zap", "yellow"),
        ("Ads", "i-lucide-megaphone", "fuchsia"),
        ("Clay & glazes", "i-lucide-palette", "orange"),
        ("Tools & equipment", "i-lucide-wrench", "slate"),
        ("Furniture & shelves", "i-lucide-armchair", "stone"),
        ("Packaging & print (boxes, bags, business cards)", "i-lucide-package", "lime"),
        ("Supplies (dm, Pepco, Temu…)", "i-lucide-shopping-bag", "cyan"),
        ("Team payouts (Tijana, Stefan)", "i-lucide-users", "violet"),
        ("Transport & fuel", "i-lucide-car", "blue"),
        ("Food & coffee", "i-lucide-coffee", "amber"),
        ("Other expense", "i-lucide-circle-minus", "neutral"),
    ],
}


def unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


# --- Months -----------------------------------------------------------------


def parse_month(value: str) -> tuple[dt.date, dt.date]:
    """ "2026-11" → (1 Nov, 1 Dec): the month as a half-open range."""
    try:
        year, month = (int(part) for part in value.split("-"))
        start = dt.date(year, month, 1)
    except ValueError as exc:
        raise unprocessable("A month is written YYYY-MM") from exc
    return start, next_month(start)


def next_month(day: dt.date) -> dt.date:
    return dt.date(day.year + day.month // 12, day.month % 12 + 1, 1)


def month_key(day: dt.date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


# --- Defaults ---------------------------------------------------------------


async def ensure_accounts(session: AsyncSession) -> None:
    """The cash jar and the bank account, created the first time the book is
    opened — no seeding step to forget. Archived accounts count as there."""
    if await session.scalar(select(func.count()).select_from(MoneyAccount)):
        return
    for order, (name, kind) in enumerate(DEFAULT_ACCOUNTS):
        session.add(
            MoneyAccount(
                name=name,
                kind=kind,
                currency="RSD",
                opening_balance=ZERO,
                opening_date=BOOK_START,
                sort_order=order,
            )
        )
    await session.flush()


async def ensure_categories(session: AsyncSession) -> None:
    if await session.scalar(select(func.count()).select_from(MoneyCategory)):
        return
    for direction, rows in DEFAULT_CATEGORIES.items():
        for order, (name, icon, color) in enumerate(rows):
            session.add(
                MoneyCategory(
                    name=name, direction=direction, icon=icon, color=color, sort_order=order
                )
            )
    await session.flush()


# --- Lookups ----------------------------------------------------------------


async def get_account(session: AsyncSession, account_id: uuid.UUID) -> MoneyAccount:
    account = await session.get(MoneyAccount, account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return account


async def get_category(session: AsyncSession, category_id: uuid.UUID) -> MoneyCategory:
    category = await session.get(MoneyCategory, category_id)
    if category is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
    return category


async def get_entry(session: AsyncSession, entry_id: uuid.UUID) -> MoneyEntry:
    entry = await session.get(MoneyEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Entry not found")
    return entry


async def entries_using_account(session: AsyncSession, account_id: uuid.UUID) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(MoneyEntry)
            .where(or_(MoneyEntry.account_id == account_id, MoneyEntry.to_account_id == account_id))
        )
        or 0
    )


async def entries_using_category(session: AsyncSession, category_id: uuid.UUID) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(MoneyEntry)
            .where(MoneyEntry.category_id == category_id)
        )
        or 0
    )


async def check_category_name(
    session: AsyncSession, name: str, direction: Direction, except_id: uuid.UUID | None = None
) -> None:
    """Two "Ads" in expenses would split one question in two."""
    query = select(MoneyCategory.id).where(
        func.lower(MoneyCategory.name) == name.lower(), MoneyCategory.direction == direction
    )
    if except_id is not None:
        query = query.where(MoneyCategory.id != except_id)
    if await session.scalar(query.limit(1)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"There is already a {direction.value} category called {name}",
        )


async def check_opening_date(
    session: AsyncSession, account: MoneyAccount, opening_date: dt.date
) -> None:
    """The book of an account starts on its opening date: moving that date
    past entries already in it would count them twice."""
    earliest = await session.scalar(
        select(func.min(MoneyEntry.date)).where(
            or_(MoneyEntry.account_id == account.id, MoneyEntry.to_account_id == account.id)
        )
    )
    if earliest is not None and earliest < opening_date:
        raise unprocessable(
            f"{account.name} has entries from {earliest.isoformat()}, "
            "before that opening date — open it on or before then"
        )


# --- The rules an entry follows ----------------------------------------------


async def apply_rules(
    session: AsyncSession, entry: MoneyEntry, touched: set[str], creating: bool = False
) -> None:
    """Run after the request's fields were set on the entry (`touched` names
    them). Fills what was left out, then refuses what does not add up:

    - income and expense need a category of the same direction, and no
      second account;
    - a transfer needs a second account, different from the first, and no
      category — it moves money, it is not earned or spent;
    - "needs invoice" only means something on income, and is cleared on
      anything else;
    - an archived account or category takes no new lines (old ones keep it);
    - nothing lands in an account before the day its book opens.

    On an edit that changes the kind, the field the new kind does not use is
    cleared unless the request set it — so a PATCH of just `kind` works.
    """
    with session.no_autoflush:
        await _check_entry(session, entry, touched, creating)


async def _check_entry(
    session: AsyncSession, entry: MoneyEntry, touched: set[str], creating: bool
) -> None:
    if entry.kind != EntryKind.TRANSFER and "to_account_id" not in touched:
        entry.to_account_id = None
    if entry.kind == EntryKind.TRANSFER and "category_id" not in touched:
        entry.category_id = None

    account = await session.get(MoneyAccount, entry.account_id)
    if account is None:
        raise unprocessable("That account does not exist")
    if account.archived and (creating or "account_id" in touched):
        raise unprocessable(f"{account.name} is archived")

    if entry.currency is None:
        entry.currency = account.currency

    accounts = [account]

    if entry.kind == EntryKind.TRANSFER:
        if entry.to_account_id is None:
            raise unprocessable("A transfer needs the account the money went to")
        if entry.to_account_id == entry.account_id:
            raise unprocessable("A transfer goes from one account to another")
        if entry.category_id is not None:
            raise unprocessable("A transfer has no category — it is your own money moving")
        target = await session.get(MoneyAccount, entry.to_account_id)
        if target is None:
            raise unprocessable("The account the money went to does not exist")
        if target.archived and (creating or "to_account_id" in touched):
            raise unprocessable(f"{target.name} is archived")
        accounts.append(target)
    else:
        if entry.to_account_id is not None:
            raise unprocessable("Only a transfer goes to a second account")
        if entry.category_id is None:
            raise unprocessable(
                "Pick a category for this income"
                if entry.kind == EntryKind.INCOME
                else "Pick a category for this expense"
            )
        category = await session.get(MoneyCategory, entry.category_id)
        if category is None:
            raise unprocessable("That category does not exist")
        if category.direction.value != entry.kind.value:
            raise unprocessable(
                f"{category.name} is an {category.direction.value} category, "
                f"and this line is an {entry.kind.value}"
            )
        if category.archived and (creating or "category_id" in touched):
            raise unprocessable(f"{category.name} is archived")

    if entry.kind != EntryKind.INCOME:
        entry.needs_invoice = False

    for each in accounts:
        if entry.date < each.opening_date:
            raise unprocessable(
                f"The book of {each.name} opens on {each.opening_date.isoformat()} — "
                "move its opening date back in Money settings to enter older lines"
            )


# --- Search -----------------------------------------------------------------


def entry_filters(
    start: dt.date | None,
    end: dt.date | None,
    account_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    kind: EntryKind | None = None,
    q: str | None = None,
) -> list:
    filters = []
    if start is not None:
        filters.append(MoneyEntry.date >= start)
    if end is not None:
        filters.append(MoneyEntry.date < end)
    if account_id is not None:
        filters.append(
            or_(MoneyEntry.account_id == account_id, MoneyEntry.to_account_id == account_id)
        )
    if category_id is not None:
        filters.append(MoneyEntry.category_id == category_id)
    if kind is not None:
        filters.append(MoneyEntry.kind == kind)
    if q and q.strip():
        pattern = f"%{q.strip().lower()}%"
        filters.append(
            or_(
                func.lower(MoneyEntry.counterparty).like(pattern),
                func.lower(MoneyEntry.note).like(pattern),
            )
        )
    return filters


async def counterparties(
    session: AsyncSession, q: str | None, limit: int = 15
) -> list[Counterparty]:
    """Names typed before, most recently used first, one per name however it
    was capitalised. Scans recent lines rather than grouping in SQL so the
    "last used for" comes with each name."""
    query = select(MoneyEntry).where(MoneyEntry.counterparty.is_not(None))
    if q and q.strip():
        query = query.where(func.lower(MoneyEntry.counterparty).like(f"%{q.strip().lower()}%"))
    result = await session.execute(
        query.order_by(MoneyEntry.date.desc(), MoneyEntry.created_at.desc()).limit(2000)
    )

    seen: dict[str, Counterparty] = {}
    for entry in result.scalars():
        key = entry.counterparty.strip().lower()
        if key in seen:
            seen[key].uses += 1
            continue
        seen[key] = Counterparty(
            name=entry.counterparty,
            uses=1,
            last_date=entry.date,
            last_kind=entry.kind,
            last_category_id=entry.category_id,
            last_account_id=entry.account_id,
        )

    names = list(seen.values())
    if q and q.strip():
        # A name that starts with what was typed beats one that merely contains it
        needle = q.strip().lower()
        names.sort(key=lambda c: not c.name.lower().startswith(needle))
    return names[:limit]


# --- The month --------------------------------------------------------------


Movements = dict[tuple[uuid.UUID, str], dict[str, Decimal]]


async def movements(session: AsyncSession, start: dt.date | None, end: dt.date) -> Movements:
    """Per (account, currency): income, expense, transfers out and in, for
    entries dated in [start, end) — from the very beginning when no start."""
    sums: Movements = defaultdict(lambda: defaultdict(Decimal))

    outgoing = (
        select(
            MoneyEntry.account_id,
            MoneyEntry.currency,
            MoneyEntry.kind,
            func.sum(MoneyEntry.amount),
        )
        .where(*entry_filters(start, end))
        .group_by(MoneyEntry.account_id, MoneyEntry.currency, MoneyEntry.kind)
    )
    for account_id, currency, kind, total in await session.execute(outgoing):
        field = {
            EntryKind.INCOME: "income",
            EntryKind.EXPENSE: "expense",
            EntryKind.TRANSFER: "transfers_out",
        }[EntryKind(kind)]
        sums[(account_id, currency)][field] += Decimal(total or 0)

    incoming = (
        select(MoneyEntry.to_account_id, MoneyEntry.currency, func.sum(MoneyEntry.amount))
        .where(*entry_filters(start, end), MoneyEntry.kind == EntryKind.TRANSFER)
        .group_by(MoneyEntry.to_account_id, MoneyEntry.currency)
    )
    for account_id, currency, total in await session.execute(incoming):
        sums[(account_id, currency)]["transfers_in"] += Decimal(total or 0)

    return sums


def _rsd_first(item: tuple[str, object]) -> tuple[bool, str]:
    """Dinars first — most of the book is in them — then the rest A–Z."""
    return (item[0] != "RSD", item[0])


def net_of(sums: dict[str, Decimal]) -> Decimal:
    return sums["income"] - sums["expense"] + sums["transfers_in"] - sums["transfers_out"]


async def month_summary(session: AsyncSession, month: str) -> MonthSummary:
    """Per account and currency: where the month started (opening balance +
    every movement before it), what came in, went out and moved, and where it
    ended. Then the same per currency over all accounts — where transfers
    cancel out — and income and expenses by category."""
    start, end = parse_month(month)

    accounts = list(
        (
            await session.execute(
                select(MoneyAccount).order_by(MoneyAccount.sort_order, MoneyAccount.name)
            )
        ).scalars()
    )
    before = await movements(session, None, start)
    during = await movements(session, start, end)

    rows: list[AccountMonth] = []
    totals: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

    for account in accounts:
        # The book has opened by the end of this month: its opening balance counts
        opened = account.opening_date < end
        currencies = {currency for (aid, currency) in (*before, *during) if aid == account.id}
        if opened:
            currencies.add(account.currency)

        for currency in sorted(currencies, key=lambda c: (c != account.currency, c)):
            past = before.get((account.id, currency), defaultdict(Decimal))
            now = during.get((account.id, currency), defaultdict(Decimal))
            opening = net_of(past)
            if opened and currency == account.currency:
                opening += account.opening_balance
            closing = opening + net_of(now)

            # An archived account drops out once it is empty and quiet
            if account.archived and not opening and not closing and not any(now.values()):
                continue

            rows.append(
                AccountMonth(
                    account_id=account.id,
                    name=account.name,
                    kind=account.kind,
                    archived=account.archived,
                    currency=currency,
                    opening=float(opening),
                    income=float(now["income"]),
                    expense=float(now["expense"]),
                    transfers_in=float(now["transfers_in"]),
                    transfers_out=float(now["transfers_out"]),
                    closing=float(closing),
                )
            )
            bucket = totals[currency]
            bucket["opening"] += opening
            bucket["income"] += now["income"]
            bucket["expense"] += now["expense"]
            bucket["closing"] += closing

    # --- By category
    by_category = await session.execute(
        select(
            MoneyEntry.category_id,
            MoneyEntry.currency,
            func.sum(MoneyEntry.amount),
            func.count(),
        )
        .where(*entry_filters(start, end), MoneyEntry.kind != EntryKind.TRANSFER)
        .group_by(MoneyEntry.category_id, MoneyEntry.currency)
    )
    category_rows = [
        (cid, currency, Decimal(total or 0), count) for cid, currency, total, count in by_category
    ]
    categories = {
        c.id: c
        for c in (
            await session.execute(
                select(MoneyCategory).where(
                    MoneyCategory.id.in_({cid for cid, *_ in category_rows})
                )
            )
        ).scalars()
    }
    flow: dict[tuple[Direction, str], Decimal] = defaultdict(Decimal)
    for cid, currency, total, _ in category_rows:
        flow[(categories[cid].direction, currency)] += total

    category_months = sorted(
        (
            CategoryMonth(
                category_id=cid,
                name=categories[cid].name,
                direction=categories[cid].direction,
                color=categories[cid].color,
                icon=categories[cid].icon,
                currency=currency,
                amount=float(total),
                count=count,
                share=float(total / flow[(categories[cid].direction, currency)])
                if flow[(categories[cid].direction, currency)]
                else 0.0,
            )
            for cid, currency, total, count in category_rows
        ),
        key=lambda row: (
            row.direction != Direction.INCOME,
            row.currency != "RSD",
            row.currency,
            -row.amount,
        ),
    )

    # --- Owed an invoice
    invoices = await session.execute(
        select(MoneyEntry.currency, func.sum(MoneyEntry.amount), func.count())
        .where(*entry_filters(start, end), MoneyEntry.needs_invoice.is_(True))
        .group_by(MoneyEntry.currency)
    )

    entry_count = (
        await session.scalar(
            select(func.count()).select_from(MoneyEntry).where(*entry_filters(start, end))
        )
        or 0
    )

    return MonthSummary(
        month=month_key(start),
        start=start,
        end=end - dt.timedelta(days=1),
        accounts=rows,
        totals=[
            CurrencyTotals(
                currency=currency,
                opening=float(sums["opening"]),
                income=float(sums["income"]),
                expense=float(sums["expense"]),
                net=float(sums["income"] - sums["expense"]),
                closing=float(sums["closing"]),
            )
            for currency, sums in sorted(totals.items(), key=_rsd_first)
        ],
        categories=category_months,
        to_invoice=[
            InvoiceTotals(currency=currency, amount=float(total or 0), count=count)
            for currency, total, count in invoices
        ],
        entry_count=entry_count,
    )


async def year_summary(session: AsyncSession, year: int) -> YearSummary:
    """Twelve months of income, expenses and net, per currency. Transfers
    are not income or expense, so they are not here."""
    start, end = dt.date(year, 1, 1), dt.date(year + 1, 1, 1)
    result = await session.execute(
        select(MoneyEntry.date, MoneyEntry.kind, MoneyEntry.currency, func.sum(MoneyEntry.amount))
        .where(*entry_filters(start, end), MoneyEntry.kind != EntryKind.TRANSFER)
        .group_by(MoneyEntry.date, MoneyEntry.kind, MoneyEntry.currency)
    )

    months: dict[int, dict[str, dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(Decimal))
    )
    for day, kind, currency, total in result:
        months[day.month][currency][EntryKind(kind).value] += Decimal(total or 0)

    def flows(by_currency: dict[str, dict[str, Decimal]]) -> list[FlowTotals]:
        return [
            FlowTotals(
                currency=currency,
                income=float(sums["income"]),
                expense=float(sums["expense"]),
                net=float(sums["income"] - sums["expense"]),
            )
            for currency, sums in sorted(by_currency.items(), key=_rsd_first)
        ]

    whole: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for by_currency in months.values():
        for currency, sums in by_currency.items():
            for field, value in sums.items():
                whole[currency][field] += value

    return YearSummary(
        year=year,
        months=[
            YearMonth(month=f"{year:04d}-{month:02d}", totals=flows(months.get(month, {})))
            for month in range(1, 13)
        ],
        totals=flows(whole),
    )
