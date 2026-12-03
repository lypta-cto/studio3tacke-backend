"""
Money — the rules an entry follows, the defaults the book starts with, and
the sums the Money page shows: the month, the year, the balance and counts.

Kept out of the routers so the maths can be read (and tested) in one place.
Every sum is per currency; nothing is ever converted.

Two books share the accounts. Balances are physical (the jar holds both
books' money); income, expenses and the result are per book — the studio's
unless asked otherwise. A refund is money out that reduces income.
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
    Book,
    Direction,
    EntryKind,
    ExpenseGroup,
    MoneyAccount,
    MoneyCategory,
    MoneyCount,
    MoneyEntry,
)
from app.models.sales import Sale, Voucher
from app.models.studio import Booking, ClassSession, Client, Enrollment
from app.models.team import TeamMember
from app.schemas.money import (
    AccountBalance,
    AccountMonth,
    Balance,
    BalanceTotals,
    CategoryMonth,
    CountBrief,
    Counterparty,
    CountRead,
    CurrencyAmount,
    CurrencyTotals,
    EntryRead,
    FlowTotals,
    GroupMonth,
    InvoiceTotals,
    MonthSummary,
    PayoutMonth,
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

G = ExpenseGroup

# (name, lucide icon, Tailwind colour, expense group) — from what her notes say
DEFAULT_CATEGORIES: dict[Direction, list[tuple[str, str, str, ExpenseGroup | None]]] = {
    Direction.INCOME: [
        ("Workshop", "i-lucide-hand", "emerald", None),
        ("Course", "i-lucide-graduation-cap", "teal", None),
        ("Voucher", "i-lucide-ticket", "sky", None),
        ("Birthday party", "i-lucide-cake", "pink", None),
        ("Team building", "i-lucide-building-2", "indigo", None),
        ("Services (kiln firing…)", "i-lucide-flame", "orange", None),
        ("Product sale", "i-lucide-amphora", "amber", None),
        ("Other income", "i-lucide-circle-plus", "neutral", None),
    ],
    Direction.EXPENSE: [
        ("Rent", "i-lucide-house", "red", G.FIXED),
        ("Taxes & fees", "i-lucide-landmark", "slate", G.FIXED),
        ("Electricity & utilities", "i-lucide-zap", "yellow", G.VARIABLE),
        ("Ads", "i-lucide-megaphone", "fuchsia", G.MARKETING),
        (
            "Packaging & print (boxes, bags, business cards)",
            "i-lucide-package",
            "lime",
            G.MARKETING,
        ),
        ("Clay & glazes", "i-lucide-palette", "orange", G.MATERIALS),
        ("Tools & equipment", "i-lucide-wrench", "slate", G.MATERIALS),
        ("Furniture & shelves", "i-lucide-armchair", "stone", G.MATERIALS),
        ("Supplies (dm, Pepco, Temu…)", "i-lucide-shopping-bag", "cyan", G.MATERIALS),
        ("Team payouts (Tijana, Stefan)", "i-lucide-users", "violet", G.PAYOUTS),
        ("Profit split", "i-lucide-split", "purple", G.PAYOUTS),
        ("Transport & fuel", "i-lucide-car", "blue", G.OTHER),
        ("Food & coffee", "i-lucide-coffee", "amber", G.OTHER),
        ("Other expense", "i-lucide-circle-minus", "neutral", G.OTHER),
    ],
}

# The category a count's difference is written in, made when first needed
ADJUSTMENT_CATEGORY = "Count difference"

# Links that say what an income line or a refund pays for
PAYMENT_LINKS = ("booking_id", "enrollment_id", "voucher_id", "sale_id")


def unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def base_name(name: str) -> str:
    """ "Supplies (dm, Pepco, Temu…)" → "supplies": seeded names carry a hint."""
    return name.split(" (")[0].strip().lower()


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
        for order, (name, icon, color, group) in enumerate(rows):
            session.add(
                MoneyCategory(
                    name=name,
                    direction=direction,
                    icon=icon,
                    color=color,
                    group=group,
                    sort_order=order,
                )
            )
    await session.flush()


async def find_category(
    session: AsyncSession, direction: Direction, names: list[str]
) -> MoneyCategory:
    """The first of `names` (by name without its hint, not archived) in that
    direction; "Other income" / "Other expense"; then the first one in use.
    Renaming a category in Money settings falls back instead of failing."""
    await ensure_categories(session)
    active = list(
        (
            await session.execute(
                select(MoneyCategory)
                .where(MoneyCategory.direction == direction, MoneyCategory.archived.is_(False))
                .order_by(MoneyCategory.sort_order, MoneyCategory.name)
            )
        ).scalars()
    )
    by_name = {base_name(c.name): c for c in active}
    other = "other income" if direction == Direction.INCOME else "other expense"
    for name in [*names, other]:
        if base_name(name) in by_name:
            return by_name[base_name(name)]
    if active:
        return active[0]
    raise unprocessable(f"There is no {direction.value} category in Money for this line")


async def default_account(session: AsyncSession) -> MoneyAccount:
    """The cash jar — the studio is mostly paid in cash; the first account in
    use when it is gone or archived."""
    await ensure_accounts(session)
    active = list(
        (
            await session.execute(
                select(MoneyAccount)
                .where(MoneyAccount.archived.is_(False))
                .order_by(MoneyAccount.sort_order, MoneyAccount.name)
            )
        ).scalars()
    )
    for account in active:
        if account.name.lower() == "cash jar":
            return account
    if active:
        return active[0]
    raise unprocessable("There is no account in Money to put this payment in")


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
      second account; a refund needs an income category (it reduces that
      income);
    - a transfer needs a second account, different from the first, and no
      category — it moves money, it is not earned or spent; it has no links
      and sits in the studio's book;
    - "needs invoice" only means something on income, and is cleared on
      anything else;
    - only income and refunds say what they pay for (a booking, a course
      block, a voucher or a sale — one of them); only an expense names the
      session it was spent on or the team member it paid out to;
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
    if entry.book is None:
        entry.book = Book.STUDIO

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
        entry.book = Book.STUDIO
    else:
        if entry.to_account_id is not None:
            raise unprocessable("Only a transfer goes to a second account")
        wanted = Direction.INCOME if entry.kind == EntryKind.REFUND else Direction(entry.kind)
        if entry.category_id is None:
            raise unprocessable(
                {
                    EntryKind.INCOME: "Pick a category for this income",
                    EntryKind.EXPENSE: "Pick a category for this expense",
                    EntryKind.REFUND: "Pick the income category this refund gives back",
                }[entry.kind]
            )
        category = await session.get(MoneyCategory, entry.category_id)
        if category is None:
            raise unprocessable("That category does not exist")
        if category.direction != wanted:
            if entry.kind == EntryKind.REFUND:
                raise unprocessable(
                    f"{category.name} is an expense category — a refund gives back income"
                )
            raise unprocessable(
                f"{category.name} is an {category.direction.value} category, "
                f"and this line is an {entry.kind.value}"
            )
        if category.archived and (creating or "category_id" in touched):
            raise unprocessable(f"{category.name} is archived")

    await _check_links(session, entry)

    if entry.kind != EntryKind.INCOME:
        entry.needs_invoice = False

    for each in accounts:
        if entry.date < each.opening_date:
            raise unprocessable(
                f"The book of {each.name} opens on {each.opening_date.isoformat()} — "
                "move its opening date back in Money settings to enter older lines"
            )


async def _check_links(session: AsyncSession, entry: MoneyEntry) -> None:
    links = [name for name in PAYMENT_LINKS if getattr(entry, name) is not None]
    if entry.kind == EntryKind.TRANSFER:
        if links or entry.session_id or entry.team_member_id or entry.client_id:
            raise unprocessable("A transfer is your own money moving — it is for no one")
        return
    if links and entry.kind not in (EntryKind.INCOME, EntryKind.REFUND):
        raise unprocessable(
            "Only money in (or a refund) pays for a booking, block, voucher or sale"
        )
    if len(links) > 1:
        raise unprocessable(
            "A line pays for one thing: a booking, a course block, a voucher or a sale"
        )
    if entry.session_id is not None and entry.kind != EntryKind.EXPENSE:
        raise unprocessable("Only an expense is a cost of a session")
    if entry.team_member_id is not None and entry.kind != EntryKind.EXPENSE:
        raise unprocessable("Only an expense is paid out to the team")

    for name, model, what in (
        ("booking_id", Booking, "booking"),
        ("enrollment_id", Enrollment, "course block"),
        ("voucher_id", Voucher, "voucher"),
        ("sale_id", Sale, "sale"),
        ("session_id", ClassSession, "session"),
        ("client_id", Client, "client"),
        ("team_member_id", TeamMember, "team member"),
    ):
        value = getattr(entry, name)
        if value is not None and await session.get(model, value) is None:
            raise unprocessable(f"That {what} does not exist")


# --- Search -----------------------------------------------------------------


def entry_filters(
    start: dt.date | None,
    end: dt.date | None,
    account_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
    kind: EntryKind | None = None,
    q: str | None = None,
    book: Book | None = None,
    client_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    team_member_id: uuid.UUID | None = None,
) -> list:
    """`book`: that book's lines, and every transfer (they belong to no book)."""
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
    if book is not None:
        filters.append(or_(MoneyEntry.book == book, MoneyEntry.kind == EntryKind.TRANSFER))
    if client_id is not None:
        filters.append(MoneyEntry.client_id == client_id)
    if session_id is not None:
        filters.append(MoneyEntry.session_id == session_id)
    if team_member_id is not None:
        filters.append(MoneyEntry.team_member_id == team_member_id)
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


# --- Movements ----------------------------------------------------------------


Movements = dict[tuple[uuid.UUID, str], dict[str, Decimal]]


async def movements(
    session: AsyncSession, start: dt.date | None, end: dt.date, book: Book | None = None
) -> Movements:
    """Per (account, currency): income, refunds, expense, transfers out and
    in, for entries dated in [start, end) — from the very beginning when no
    start. With a book, what the other book's lines moved is `other_books`
    (signed) instead."""
    sums: Movements = defaultdict(lambda: defaultdict(Decimal))

    outgoing = (
        select(
            MoneyEntry.account_id,
            MoneyEntry.currency,
            MoneyEntry.kind,
            MoneyEntry.book,
            func.sum(MoneyEntry.amount),
        )
        .where(*entry_filters(start, end))
        .group_by(MoneyEntry.account_id, MoneyEntry.currency, MoneyEntry.kind, MoneyEntry.book)
    )
    for account_id, currency, kind, entry_book, total in await session.execute(outgoing):
        kind = EntryKind(kind)
        total = Decimal(total or 0)
        bucket = sums[(account_id, currency)]
        if kind == EntryKind.TRANSFER:
            bucket["transfers_out"] += total
        elif book is not None and Book(entry_book) != book:
            bucket["other_books"] += total if kind == EntryKind.INCOME else -total
        else:
            field = {
                EntryKind.INCOME: "income",
                EntryKind.EXPENSE: "expense",
                EntryKind.REFUND: "refunds",
            }[kind]
            bucket[field] += total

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
    return (
        sums["income"]
        - sums["refunds"]
        - sums["expense"]
        + sums["transfers_in"]
        - sums["transfers_out"]
        + sums["other_books"]
    )


async def _accounts(session: AsyncSession) -> list[MoneyAccount]:
    return list(
        (
            await session.execute(
                select(MoneyAccount).order_by(MoneyAccount.sort_order, MoneyAccount.name)
            )
        ).scalars()
    )


# --- The month --------------------------------------------------------------


async def month_summary(
    session: AsyncSession, month: str, book: Book = Book.STUDIO
) -> MonthSummary:
    """Per account and currency: where the month started (opening balance +
    every movement before it), what came in, went out and moved, and where it
    ended. Then the same per currency over all accounts — where transfers
    cancel out — and income and expenses by category, expenses by group, the
    marketing total, payouts per team member. Income, expenses and the result
    are the book's; balances are physical."""
    start, end = parse_month(month)

    accounts = await _accounts(session)
    before = await movements(session, None, start, book)
    during = await movements(session, start, end, book)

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
                    income=float(now["income"] - now["refunds"]),
                    refunds=float(now["refunds"]),
                    expense=float(now["expense"]),
                    transfers_in=float(now["transfers_in"]),
                    transfers_out=float(now["transfers_out"]),
                    other_books=float(now["other_books"]),
                    closing=float(closing),
                )
            )
            bucket = totals[currency]
            bucket["opening"] += opening
            bucket["income"] += now["income"] - now["refunds"]
            bucket["refunds"] += now["refunds"]
            bucket["expense"] += now["expense"]
            bucket["other_books"] += now["other_books"]
            bucket["closing"] += closing

    in_book = [
        *entry_filters(start, end),
        MoneyEntry.kind != EntryKind.TRANSFER,
        MoneyEntry.book == book,
    ]

    # --- By category: income net of refunds
    by_category = await session.execute(
        select(
            MoneyEntry.category_id,
            MoneyEntry.currency,
            MoneyEntry.kind,
            func.sum(MoneyEntry.amount),
            func.count(),
        )
        .where(*in_book)
        .group_by(MoneyEntry.category_id, MoneyEntry.currency, MoneyEntry.kind)
    )
    amounts: dict[tuple[uuid.UUID, str], Decimal] = defaultdict(Decimal)
    counts: dict[tuple[uuid.UUID, str], int] = defaultdict(int)
    for cid, currency, kind, total, count in by_category:
        sign = -1 if EntryKind(kind) == EntryKind.REFUND else 1
        amounts[(cid, currency)] += sign * Decimal(total or 0)
        counts[(cid, currency)] += count
    categories = {
        c.id: c
        for c in (
            await session.execute(
                select(MoneyCategory).where(MoneyCategory.id.in_({cid for cid, _ in amounts}))
            )
        ).scalars()
    }
    flow: dict[tuple[Direction, str], Decimal] = defaultdict(Decimal)
    for (cid, currency), total in amounts.items():
        flow[(categories[cid].direction, currency)] += total

    def share(part: Decimal, whole: Decimal) -> float:
        return float(part / whole) if whole else 0.0

    category_months = sorted(
        (
            CategoryMonth(
                category_id=cid,
                name=categories[cid].name,
                direction=categories[cid].direction,
                color=categories[cid].color,
                icon=categories[cid].icon,
                group=categories[cid].group,
                currency=currency,
                amount=float(total),
                count=counts[(cid, currency)],
                share=share(total, flow[(categories[cid].direction, currency)]),
            )
            for (cid, currency), total in amounts.items()
        ),
        key=lambda row: (
            row.direction != Direction.INCOME,
            row.currency != "RSD",
            row.currency,
            -row.amount,
        ),
    )

    # --- Expenses by group
    group_sums: dict[tuple[ExpenseGroup, str], list] = defaultdict(lambda: [ZERO, 0])
    for (cid, currency), total in amounts.items():
        category = categories[cid]
        if category.direction != Direction.EXPENSE:
            continue
        bucket = group_sums[(category.group or ExpenseGroup.OTHER, currency)]
        bucket[0] += total
        bucket[1] += counts[(cid, currency)]
    order = list(ExpenseGroup)
    groups = sorted(
        (
            GroupMonth(
                group=group,
                currency=currency,
                amount=float(total),
                count=count,
                share=share(total, flow[(Direction.EXPENSE, currency)]),
            )
            for (group, currency), (total, count) in group_sums.items()
        ),
        key=lambda row: (row.currency != "RSD", row.currency, order.index(row.group)),
    )
    marketing = [
        CurrencyAmount(currency=row.currency, amount=row.amount)
        for row in groups
        if row.group == ExpenseGroup.MARKETING
    ]

    # --- Payouts per team member
    payout_rows = await session.execute(
        select(
            MoneyEntry.team_member_id,
            MoneyEntry.currency,
            func.sum(MoneyEntry.amount),
            func.count(),
        )
        .join(MoneyCategory, MoneyCategory.id == MoneyEntry.category_id)
        .where(
            *in_book,
            MoneyEntry.kind == EntryKind.EXPENSE,
            or_(
                MoneyCategory.group == ExpenseGroup.PAYOUTS,
                MoneyEntry.team_member_id.is_not(None),
            ),
        )
        .group_by(MoneyEntry.team_member_id, MoneyEntry.currency)
    )
    payout_rows = list(payout_rows)
    team = {
        t.id: t
        for t in (
            await session.execute(
                select(TeamMember).where(
                    TeamMember.id.in_({tid for tid, *_ in payout_rows if tid is not None})
                )
            )
        ).scalars()
    }
    payouts = sorted(
        (
            PayoutMonth(
                team_member_id=tid,
                name=team[tid].name if tid is not None else "Not assigned",
                currency=currency,
                amount=float(total or 0),
                count=count,
            )
            for tid, currency, total, count in payout_rows
        ),
        key=lambda row: (
            row.team_member_id is None,
            team[row.team_member_id].sort_order if row.team_member_id else 0,
            row.currency != "RSD",
        ),
    )

    # --- Count differences, to explain
    adjustments = await session.execute(
        select(MoneyEntry.currency, MoneyEntry.kind, func.sum(MoneyEntry.amount))
        .where(*in_book, MoneyEntry.count_id.is_not(None))
        .group_by(MoneyEntry.currency, MoneyEntry.kind)
    )
    adjusted: dict[str, Decimal] = defaultdict(Decimal)
    for currency, kind, total in adjustments:
        sign = 1 if EntryKind(kind) == EntryKind.INCOME else -1
        adjusted[currency] += sign * Decimal(total or 0)

    # --- Owed an invoice
    invoices = await session.execute(
        select(MoneyEntry.currency, func.sum(MoneyEntry.amount), func.count())
        .where(*in_book, MoneyEntry.needs_invoice.is_(True))
        .group_by(MoneyEntry.currency)
    )

    entry_count = (
        await session.scalar(
            select(func.count())
            .select_from(MoneyEntry)
            .where(*entry_filters(start, end, book=book))
        )
        or 0
    )

    return MonthSummary(
        month=month_key(start),
        book=book,
        start=start,
        end=end - dt.timedelta(days=1),
        accounts=rows,
        totals=[
            CurrencyTotals(
                currency=currency,
                opening=float(sums["opening"]),
                income=float(sums["income"]),
                refunds=float(sums["refunds"]),
                expense=float(sums["expense"]),
                net=float(sums["income"] - sums["expense"]),
                other_books=float(sums["other_books"]),
                adjustments=float(adjusted.get(currency, ZERO)),
                closing=float(sums["closing"]),
            )
            for currency, sums in sorted(totals.items(), key=_rsd_first)
        ],
        categories=category_months,
        groups=groups,
        marketing=marketing,
        payouts=payouts,
        to_invoice=[
            InvoiceTotals(currency=currency, amount=float(total or 0), count=count)
            for currency, total, count in invoices
        ],
        entry_count=entry_count,
    )


async def year_summary(session: AsyncSession, year: int, book: Book = Book.STUDIO) -> YearSummary:
    """Twelve months of income (net of refunds), expenses and net, per
    currency, in one book. Transfers are not income or expense."""
    start, end = dt.date(year, 1, 1), dt.date(year + 1, 1, 1)
    result = await session.execute(
        select(MoneyEntry.date, MoneyEntry.kind, MoneyEntry.currency, func.sum(MoneyEntry.amount))
        .where(
            *entry_filters(start, end),
            MoneyEntry.kind != EntryKind.TRANSFER,
            MoneyEntry.book == book,
        )
        .group_by(MoneyEntry.date, MoneyEntry.kind, MoneyEntry.currency)
    )

    months: dict[int, dict[str, dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(Decimal))
    )
    for day, kind, currency, total in result:
        kind = EntryKind(kind)
        total = Decimal(total or 0)
        if kind == EntryKind.REFUND:
            months[day.month][currency]["income"] -= total
        else:
            months[day.month][currency][kind.value] += total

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
        book=book,
        months=[
            YearMonth(month=f"{year:04d}-{month:02d}", totals=flows(months.get(month, {})))
            for month in range(1, 13)
        ],
        totals=flows(whole),
    )


# --- Balance and counts ------------------------------------------------------


async def balances_on(session: AsyncSession, day: dt.date) -> dict[tuple[uuid.UUID, str], Decimal]:
    """What every account holds per currency at the end of `day`: its opening
    balance (once its book has opened) plus every line of every book up to
    and including that day."""
    sums = await movements(session, None, day + dt.timedelta(days=1))
    balances: dict[tuple[uuid.UUID, str], Decimal] = defaultdict(Decimal)
    for key, moved in sums.items():
        balances[key] += net_of(moved)
    for account in await _accounts(session):
        if account.opening_date <= day:
            balances[(account.id, account.currency)] += account.opening_balance
    return balances


def _count_brief(count: MoneyCount) -> CountBrief:
    return CountBrief(
        id=count.id,
        date=count.date,
        counted=float(count.counted),
        expected=float(count.expected),
        difference=float(count.counted - count.expected),
    )


async def balance(session: AsyncSession, day: dt.date) -> Balance:
    """Where the money is: each account per currency, then per currency the
    cash (jar and wallets), the bank, the rest and the total."""
    await ensure_accounts(session)
    accounts = await _accounts(session)
    balances = await balances_on(session, day)

    last_counts: dict[tuple[uuid.UUID, str], MoneyCount] = {}
    for count in (
        await session.execute(
            select(MoneyCount)
            .where(MoneyCount.date <= day)
            .order_by(MoneyCount.date, MoneyCount.created_at)
        )
    ).scalars():
        last_counts[(count.account_id, count.currency)] = count

    rows: list[AccountBalance] = []
    totals: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for account in accounts:
        currencies = {c for (aid, c) in balances if aid == account.id}
        if account.opening_date <= day:
            currencies.add(account.currency)
        for currency in sorted(currencies, key=lambda c: (c != account.currency, c)):
            amount = balances.get((account.id, currency), ZERO)
            if account.archived and not amount:
                continue
            count = last_counts.get((account.id, currency))
            rows.append(
                AccountBalance(
                    account_id=account.id,
                    name=account.name,
                    kind=account.kind,
                    archived=account.archived,
                    currency=currency,
                    balance=float(amount),
                    last_count=_count_brief(count) if count else None,
                )
            )
            where = {
                AccountKind.CASH: "cash",
                AccountKind.WALLET: "cash",
                AccountKind.BANK: "bank",
            }.get(account.kind, "other")
            totals[currency][where] += amount
            totals[currency]["total"] += amount

    return Balance(
        date=day,
        accounts=rows,
        totals=[
            BalanceTotals(
                currency=currency,
                cash=float(sums["cash"]),
                bank=float(sums["bank"]),
                other=float(sums["other"]),
                total=float(sums["total"]),
            )
            for currency, sums in sorted(totals.items(), key=_rsd_first)
        ],
    )


async def adjustment_category(session: AsyncSession, direction: Direction) -> MoneyCategory:
    """ "Count difference", in income (more was there) or expense (less was):
    made the first time it is needed, brought back if archived."""
    found = await session.scalar(
        select(MoneyCategory).where(
            func.lower(MoneyCategory.name) == ADJUSTMENT_CATEGORY.lower(),
            MoneyCategory.direction == direction,
        )
    )
    if found is None:
        last = await session.scalar(
            select(func.max(MoneyCategory.sort_order)).where(MoneyCategory.direction == direction)
        )
        found = MoneyCategory(
            name=ADJUSTMENT_CATEGORY,
            direction=direction,
            icon="i-lucide-scale",
            color="neutral",
            group=ExpenseGroup.OTHER if direction == Direction.EXPENSE else None,
            sort_order=(last or 0) + 1,
        )
        session.add(found)
        await session.flush()
    found.archived = False
    return found


async def count_read(session: AsyncSession, count: MoneyCount) -> CountRead:
    account = await session.get(MoneyAccount, count.account_id)
    entry = await session.scalar(select(MoneyEntry).where(MoneyEntry.count_id == count.id))
    return CountRead(
        id=count.id,
        account_id=count.account_id,
        account_name=account.name,
        date=count.date,
        currency=count.currency,
        counted=float(count.counted),
        expected=float(count.expected),
        difference=float(count.counted - count.expected),
        note=count.note,
        entry=EntryRead.model_validate(entry) if entry else None,
        created_at=count.created_at,
    )


async def record_count(
    session: AsyncSession,
    account: MoneyAccount,
    day: dt.date,
    currency: str,
    counted: Decimal,
    note: str | None,
    user_id: uuid.UUID | None,
) -> MoneyCount:
    """She counted the jar: the book expected what the account held at the
    end of that day; the difference is written as a "Count difference" line
    on that day, in the studio's book, pointing at the count — income when
    more was there, an expense when less. She can explain it later (edit the
    line, or add the missing ones and count again)."""
    if account.archived:
        raise unprocessable(f"{account.name} is archived")
    if day < account.opening_date:
        raise unprocessable(
            f"The book of {account.name} opens on {account.opening_date.isoformat()} — "
            "a count before that has nothing to compare with"
        )
    expected = (await balances_on(session, day)).get((account.id, currency), ZERO)
    count = MoneyCount(
        account_id=account.id,
        date=day,
        currency=currency,
        counted=counted,
        expected=expected,
        note=note,
        created_by_id=user_id,
    )
    session.add(count)
    await session.flush()

    difference = counted - expected
    if difference:
        direction = Direction.INCOME if difference > 0 else Direction.EXPENSE
        category = await adjustment_category(session, direction)
        entry = MoneyEntry(
            date=day,
            kind=EntryKind(direction.value),
            amount=abs(difference),
            currency=currency,
            account_id=account.id,
            category_id=category.id,
            book=Book.STUDIO,
            count_id=count.id,
            note=(
                f"Count: {counted:,.0f} counted, {expected:,.0f} expected"
                + (f" · {note}" if note else "")
            ),
            created_by_id=user_id,
        )
        await apply_rules(
            session,
            entry,
            {"date", "kind", "amount", "currency", "account_id", "category_id"},
            creating=True,
        )
        session.add(entry)
        await session.flush()
    return count
