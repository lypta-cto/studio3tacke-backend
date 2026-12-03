"""
Money — the rules an entry follows, the defaults the book starts with, and
the sums the Money page shows: the month, the year, the balance and counts.

Kept out of the routers so the maths can be read (and tested) in one place.
Every sum is per currency; nothing is ever converted.

Two books share the accounts. Balances are physical (the jar holds both
books' money); income, expenses and the result are per book — the studio's
unless asked otherwise. A refund is money out that reduces income.

A count's difference (an adjustment line, `count_id` set) moves the balance
but is neither income nor expense: her history starts at zero and is
incomplete, so the first count corrects it — it must not read as profit or
loss. The month shows them on their own ("Count differences").
"""

import datetime as dt
import uuid
from collections import defaultdict
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import case, event, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, attributes

from app.core.clock import LOCAL_TZ
from app.core.database import BEFORE_COMMIT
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

# Accounts that hold one currency: a card charge in EUR leaves RSD on the
# bank account. Cash (the jar, a wallet) can hold a 50 EUR note.
ONE_CURRENCY = (AccountKind.BANK, AccountKind.OTHER)

# What a count's line may change: what it was, in her words
COUNT_LINE_EDITABLE = ("category_id", "note", "counterparty")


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
    """The first of `names` (by name without its hint) in that direction —
    "Other income" / "Other expense" when none is given. When it is not
    there (renamed, deleted) the default of that name is made again, and an
    archived one is brought back: a payment never lands in some other
    category without her knowing."""
    await ensure_categories(session)
    every = list(
        (
            await session.execute(
                select(MoneyCategory)
                .where(MoneyCategory.direction == direction)
                .order_by(MoneyCategory.archived, MoneyCategory.sort_order, MoneyCategory.name)
            )
        ).scalars()
    )
    other = "Other income" if direction == Direction.INCOME else "Other expense"
    wanted = names or [other]
    active = {base_name(c.name): c for c in every if not c.archived}
    for name in wanted:
        if base_name(name) in active:
            return active[base_name(name)]
    name = wanted[0]
    for category in every:
        if base_name(category.name) == base_name(name):
            category.archived = False
            return category
    defaults = {base_name(row[0]): row for row in DEFAULT_CATEGORIES[direction]}
    full, icon, color, group = defaults.get(base_name(name), (name, None, None, None))
    if direction == Direction.EXPENSE and group is None:
        group = ExpenseGroup.OTHER
    last = max((c.sort_order for c in every), default=0)
    category = MoneyCategory(
        name=full, direction=direction, icon=icon, color=color, group=group, sort_order=last + 1
    )
    session.add(category)
    await session.flush()
    return category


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

    if (entry.original_amount is None) != (entry.original_currency is None):
        raise unprocessable("Give the original amount together with its currency")
    if entry.original_currency is not None and entry.original_currency == entry.currency:
        raise unprocessable(
            f"The original amount is for a charge in another currency than {entry.currency}"
        )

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

    # A bank account holds its own currency: a card charge in EUR took RSD
    # off it. Checked when the money changes, so old lines can still be
    # explained.
    moved = creating or bool(
        touched & {"account_id", "to_account_id", "currency", "amount", "kind"}
    )
    for each in accounts:
        if moved and each.kind in ONE_CURRENCY and entry.currency != each.currency:
            raise unprocessable(
                f"{each.name} holds {each.currency} — enter the {each.currency} that left "
                f"it as the amount, and the {_plain(entry.amount)} {entry.currency} as the "
                "original amount"
            )

    await _check_links(session, entry)

    if entry.kind != EntryKind.INCOME:
        entry.needs_invoice = False

    for each in accounts:
        if entry.date < each.opening_date:
            raise unprocessable(
                f"The book of {each.name} opens on {each.opening_date.isoformat()} — "
                "move its opening date back in Money settings to enter older lines"
            )


def _plain(amount: Decimal | None) -> str:
    """ "40", "12 500", "3.50" — as she would write it."""
    if amount is None:
        return ""
    text = f"{amount:,.2f}".replace(",", " ")
    return text[:-3] if text.endswith(".00") else text


LINKED = {
    "booking_id": (Booking, "booking"),
    "enrollment_id": (Enrollment, "course block"),
    "voucher_id": (Voucher, "voucher"),
    "sale_id": (Sale, "sale"),
}


async def paid_for(
    session: AsyncSession,
    link: str,
    target_id: uuid.UUID,
    currency: str,
    except_id: uuid.UUID | None = None,
) -> Decimal:
    """Income less refunds pointing at one thing, in its currency."""
    column = getattr(MoneyEntry, link)
    query = (
        select(MoneyEntry.kind, func.sum(MoneyEntry.amount))
        .where(
            column == target_id,
            MoneyEntry.currency == currency,
            MoneyEntry.kind.in_([EntryKind.INCOME, EntryKind.REFUND]),
        )
        .group_by(MoneyEntry.kind)
    )
    if except_id is not None:
        query = query.where(MoneyEntry.id != except_id)
    paid = ZERO
    for kind, total in await session.execute(query):
        paid += Decimal(total or 0) * (1 if EntryKind(kind) == EntryKind.INCOME else -1)
    return paid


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
        ("session_id", ClassSession, "session"),
        ("client_id", Client, "client"),
        ("team_member_id", TeamMember, "team member"),
    ):
        value = getattr(entry, name)
        if value is not None and await session.get(model, value) is None:
            raise unprocessable(f"That {what} does not exist")

    if not links:
        return
    [link] = links
    model, what = LINKED[link]
    target = await session.get(model, getattr(entry, link))
    if target is None:
        raise unprocessable(f"That {what} does not exist")
    if entry.book != Book.STUDIO:
        raise unprocessable(f"A payment for a {what} is in the studio's book")
    if link == "booking_id" and target.enrollment_id is not None:
        raise unprocessable("This class is paid with its course block — put the line on the block")
    if entry.currency != target.currency:
        raise unprocessable(f"This {what} is in {target.currency} — so is its money")
    if entry.kind == EntryKind.REFUND:
        paid = await paid_for(session, link, target.id, target.currency, except_id=entry.id)
        if entry.amount > paid:
            raise unprocessable(
                f"{_plain(paid)} {target.currency} was paid for this {what} — "
                "at most that can go back"
            )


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
    group: ExpenseGroup | None = None,
    adjustments: bool | None = None,
) -> list:
    """`book`: that book's lines, and every transfer (they belong to no book).
    `group`: lines in that expense group's categories. `adjustments`: only
    count differences (true), none of them (false), or both (null)."""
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
    if group is not None:
        filters.append(
            MoneyEntry.category_id.in_(select(MoneyCategory.id).where(MoneyCategory.group == group))
        )
    if adjustments is True:
        filters.append(MoneyEntry.count_id.is_not(None))
    elif adjustments is False:
        filters.append(MoneyEntry.count_id.is_(None))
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
    (signed) instead. Count differences are `adjustments` (signed), whatever
    their book: they correct the physical balance."""
    sums: Movements = defaultdict(lambda: defaultdict(Decimal))

    adjustment = case((MoneyEntry.count_id.is_(None), 0), else_=1)
    outgoing = (
        select(
            MoneyEntry.account_id,
            MoneyEntry.currency,
            MoneyEntry.kind,
            MoneyEntry.book,
            adjustment,
            func.sum(MoneyEntry.amount),
        )
        .where(*entry_filters(start, end))
        .group_by(
            MoneyEntry.account_id, MoneyEntry.currency, MoneyEntry.kind, MoneyEntry.book, adjustment
        )
    )
    for account_id, currency, kind, entry_book, is_count, total in await session.execute(outgoing):
        kind = EntryKind(kind)
        total = Decimal(total or 0)
        bucket = sums[(account_id, currency)]
        if is_count:
            bucket["adjustments"] += total if kind == EntryKind.INCOME else -total
        elif kind == EntryKind.TRANSFER:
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
        + sums["adjustments"]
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
                    adjustments=float(now["adjustments"]),
                    closing=float(closing),
                )
            )
            bucket = totals[currency]
            bucket["opening"] += opening
            bucket["income"] += now["income"] - now["refunds"]
            bucket["refunds"] += now["refunds"]
            bucket["expense"] += now["expense"]
            bucket["other_books"] += now["other_books"]
            bucket["adjustments"] += now["adjustments"]
            bucket["closing"] += closing

    # The book's own income and expenses: no transfers, no count differences
    in_book = [
        *entry_filters(start, end, adjustments=False),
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

    # --- What the team took out: profit split and wages
    paid_out: dict[str, Decimal] = defaultdict(Decimal)
    for row in groups:
        if row.group == ExpenseGroup.PAYOUTS:
            paid_out[row.currency] += Decimal(str(row.amount))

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
                payouts=float(paid_out[currency]),
                net_before_payouts=float(sums["income"] - sums["expense"] + paid_out[currency]),
                other_books=float(sums["other_books"]),
                adjustments=float(sums["adjustments"]),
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
    currency, in one book — with what was paid out to the team and the net
    before it. Transfers are not income or expense; count differences are
    shown on their own (every book: they correct the physical balance)."""
    start, end = dt.date(year, 1, 1), dt.date(year + 1, 1, 1)
    is_payout = case((MoneyCategory.group == ExpenseGroup.PAYOUTS, 1), else_=0)
    result = await session.execute(
        select(
            MoneyEntry.date,
            MoneyEntry.kind,
            MoneyEntry.currency,
            is_payout,
            func.sum(MoneyEntry.amount),
        )
        .outerjoin(MoneyCategory, MoneyCategory.id == MoneyEntry.category_id)
        .where(
            *entry_filters(start, end, adjustments=False),
            MoneyEntry.kind != EntryKind.TRANSFER,
            MoneyEntry.book == book,
        )
        .group_by(MoneyEntry.date, MoneyEntry.kind, MoneyEntry.currency, is_payout)
    )

    months: dict[int, dict[str, dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(Decimal))
    )
    for day, kind, currency, payout, total in result:
        kind = EntryKind(kind)
        total = Decimal(total or 0)
        if kind == EntryKind.REFUND:
            months[day.month][currency]["income"] -= total
        else:
            months[day.month][currency][kind.value] += total
            if kind == EntryKind.EXPENSE and payout:
                months[day.month][currency]["payouts"] += total

    counted = await session.execute(
        select(MoneyEntry.date, MoneyEntry.kind, MoneyEntry.currency, func.sum(MoneyEntry.amount))
        .where(*entry_filters(start, end, adjustments=True))
        .group_by(MoneyEntry.date, MoneyEntry.kind, MoneyEntry.currency)
    )
    for day, kind, currency, total in counted:
        sign = 1 if EntryKind(kind) == EntryKind.INCOME else -1
        months[day.month][currency]["adjustments"] += sign * Decimal(total or 0)

    def flows(by_currency: dict[str, dict[str, Decimal]]) -> list[FlowTotals]:
        return [
            FlowTotals(
                currency=currency,
                income=float(sums["income"]),
                expense=float(sums["expense"]),
                net=float(sums["income"] - sums["expense"]),
                payouts=float(sums["payouts"]),
                net_before_payouts=float(sums["income"] - sums["expense"] + sums["payouts"]),
                adjustments=float(sums["adjustments"]),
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
    """She counted the jar: the balance was `counted` at the end of that day.
    The book's figure then is `expected`; the difference is a "Count
    difference" line on that day, pointing at the count — more there, or
    less. Not income, not expense: it corrects the balance. Entered in any
    order: every count of the account is worked out again (`recount`)."""
    if account.archived:
        raise unprocessable(f"{account.name} is archived")
    if day < account.opening_date:
        raise unprocessable(
            f"The book of {account.name} opens on {account.opening_date.isoformat()} — "
            "a count before that has nothing to compare with"
        )
    if account.kind in ONE_CURRENCY and currency != account.currency:
        raise unprocessable(f"{account.name} holds {account.currency} — count it in that")
    count = MoneyCount(
        account_id=account.id,
        date=day,
        currency=currency,
        counted=counted,
        expected=ZERO,
        note=note,
        created_by_id=user_id,
    )
    session.add(count)
    await session.flush()
    await recount(session, account.id)
    return count


# --- Counts follow the lines they count ------------------------------------------
#
# A count says "the balance was X at the end of that day". What the book
# expected then depends on every line up to that day and on the counts
# before it, so a line typed later for an earlier day — or a count entered
# for a day before another — changes the counts after it. Rather than trust
# every write path to remember, a flush notes the accounts whose lines
# changed, and before the request commits their counts are worked out again.

RECOUNT = "money_recount"  # session.info: accounts whose counts are to be redone
RECOUNTING = "money_recounting"  # set while `recount` writes, so it is not noted


def _accounts_of(entry: MoneyEntry) -> set[uuid.UUID]:
    found = {entry.account_id, entry.to_account_id}
    for name in ("account_id", "to_account_id"):
        found.update(attributes.get_history(entry, name).deleted or ())
    return {account_id for account_id in found if account_id is not None}


@event.listens_for(Session, "before_flush")
def _note_changes(session: Session, _context, _instances) -> None:
    if session.info.get(RECOUNTING):
        return
    pending: set[uuid.UUID] = session.info.setdefault(RECOUNT, set())
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, MoneyEntry) and obj.count_id is None:
            pending |= _accounts_of(obj)
        elif isinstance(obj, MoneyCount) and obj.account_id is not None:
            pending.add(obj.account_id)
        elif isinstance(obj, MoneyAccount) and obj.id is not None and obj not in session.new:
            pending.add(obj.id)


async def recount_pending(session: AsyncSession) -> None:
    """Before a commit: the counts of every account whose lines changed."""
    await session.flush()
    pending = session.info.pop(RECOUNT, set())
    for account_id in pending:
        if await session.scalar(
            select(MoneyCount.id).where(MoneyCount.account_id == account_id).limit(1)
        ):
            await recount(session, account_id)


def _signed(kind: EntryKind, amount: Decimal, account_id, to_account_id, mine) -> Decimal:
    """What a line did to account `mine`."""
    if kind == EntryKind.TRANSFER:
        return amount if to_account_id == mine else -amount if account_id == mine else ZERO
    return amount if kind == EntryKind.INCOME else -amount


def _count_cutoff(count: MoneyCount) -> dt.datetime | None:
    """A count typed on the day it is about is the jar *at that moment*: lines
    of that day entered after it happened after the counting, so they move the
    balance, not the difference. A count typed later for an earlier day is the
    jar at the end of that day (None: the whole day counts)."""
    created = count.created_at
    if created is None:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.UTC)
    return created if created.astimezone(LOCAL_TZ).date() == count.date else None


def _before(created: dt.datetime | None, cutoff: dt.datetime) -> bool:
    if created is None:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.UTC)
    return created < cutoff


async def recount(session: AsyncSession, account_id: uuid.UUID) -> None:
    """Every count of the account, oldest first: expected = the opening
    balance + every line up to its moment (`_count_cutoff`; count lines left out) +
    the differences of the counts before it; the difference is counted −
    expected, and its line is written, changed or removed to match."""
    account = await session.get(MoneyAccount, account_id)
    if account is None:
        return
    counts = list(
        (
            await session.execute(
                select(MoneyCount)
                .where(MoneyCount.account_id == account_id)
                .order_by(MoneyCount.date, MoneyCount.created_at, MoneyCount.id)
            )
        ).scalars()
    )
    if not counts:
        return
    lines = {
        line.count_id: line
        for line in (
            await session.execute(
                select(MoneyEntry).where(MoneyEntry.count_id.in_([c.id for c in counts]))
            )
        ).scalars()
    }
    session.info[RECOUNTING] = True
    try:
        by_currency: dict[str, list[MoneyCount]] = defaultdict(list)
        for count in counts:
            by_currency[count.currency].append(count)
        for currency, mine in by_currency.items():
            rows = sorted(
                await session.execute(
                    select(
                        MoneyEntry.date,
                        MoneyEntry.kind,
                        MoneyEntry.amount,
                        MoneyEntry.account_id,
                        MoneyEntry.to_account_id,
                        MoneyEntry.created_at,
                    ).where(
                        MoneyEntry.currency == currency,
                        MoneyEntry.count_id.is_(None),
                        MoneyEntry.date <= mine[-1].date,
                        or_(
                            MoneyEntry.account_id == account_id,
                            MoneyEntry.to_account_id == account_id,
                        ),
                    )
                ),
                key=lambda row: row[0],
            )
            earlier = ZERO
            for count in mine:
                cutoff = _count_cutoff(count)
                raw = sum(
                    (
                        _signed(EntryKind(kind), Decimal(amount), source, target, account_id)
                        for day, kind, amount, source, target, created in rows
                        if day < count.date
                        or (day == count.date and (cutoff is None or _before(created, cutoff)))
                    ),
                    ZERO,
                )
                opening = (
                    account.opening_balance
                    if currency == account.currency and account.opening_date <= count.date
                    else ZERO
                )
                expected = opening + raw + earlier
                difference = count.counted - expected
                count.expected = expected
                await _count_line(session, account, count, difference, lines.get(count.id))
                earlier += difference
        await session.flush()
    finally:
        session.info.pop(RECOUNTING, None)


async def _count_line(
    session: AsyncSession,
    account: MoneyAccount,
    count: MoneyCount,
    difference: Decimal,
    line: MoneyEntry | None,
) -> None:
    """The count's line follows its difference. Her category and note stay
    (they explain it) unless the difference changed sides."""
    if not difference:
        if line is not None:
            await session.delete(line)
        return
    direction = Direction.INCOME if difference > 0 else Direction.EXPENSE
    note = f"Count: {_plain(count.counted)} counted, {_plain(count.expected)} expected" + (
        f" · {count.note}" if count.note else ""
    )
    if line is None:
        category = await adjustment_category(session, direction)
        session.add(
            MoneyEntry(
                date=count.date,
                kind=EntryKind(direction.value),
                amount=abs(difference),
                currency=count.currency,
                account_id=account.id,
                category_id=category.id,
                book=Book.STUDIO,
                count_id=count.id,
                note=note,
                needs_invoice=False,
                created_by_id=count.created_by_id,
            )
        )
        return
    if line.kind != EntryKind(direction.value):
        line.kind = EntryKind(direction.value)
        line.category_id = (await adjustment_category(session, direction)).id
    line.amount = abs(difference)
    line.date = count.date
    line.currency = count.currency
    line.account_id = account.id
    line.book = Book.STUDIO
    if line.note is None or line.note.startswith("Count: "):
        line.note = note


BEFORE_COMMIT.append(recount_pending)
