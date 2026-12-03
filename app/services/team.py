"""Team — seeded with Milica, Tijana and Stefan the first time it is read (an
existing book got them in the migration), the people a session's "who ran
it" and a payout point at."""

import datetime as dt
import uuid
from collections import defaultdict
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.money import Book, EntryKind, MoneyEntry
from app.models.studio import ClassSession, SessionStatus
from app.models.team import DEFAULT_TEAM, TeamMember, session_team
from app.schemas.money import CurrencyAmount
from app.schemas.team import TeamBrief, TeamRead
from app.services.money import unprocessable


async def ensure_team(db: AsyncSession) -> None:
    if await db.scalar(select(func.count()).select_from(TeamMember)):
        return
    for order, name in enumerate(DEFAULT_TEAM):
        db.add(TeamMember(name=name, active=True, sort_order=order))
    await db.flush()


async def get_member(db: AsyncSession, member_id: uuid.UUID) -> TeamMember:
    member = await db.get(TeamMember, member_id)
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team member not found")
    return member


async def members(db: AsyncSession, include_inactive: bool = True) -> list[TeamMember]:
    await ensure_team(db)
    query = select(TeamMember).order_by(TeamMember.sort_order, TeamMember.name)
    if not include_inactive:
        query = query.where(TeamMember.active.is_(True))
    return list((await db.execute(query)).scalars())


async def check_team_ids(db: AsyncSession, ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """The team named for a session: each exists; once each, in the order given."""
    seen: list[uuid.UUID] = []
    for member_id in ids:
        if member_id in seen:
            continue
        if await db.get(TeamMember, member_id) is None:
            raise unprocessable("That team member does not exist")
        seen.append(member_id)
    return seen


async def set_session_team(db: AsyncSession, session_id: uuid.UUID, ids: list[uuid.UUID]) -> None:
    ids = await check_team_ids(db, ids)
    await db.execute(session_team.delete().where(session_team.c.session_id == session_id))
    for member_id in ids:
        await db.execute(
            session_team.insert().values(session_id=session_id, team_member_id=member_id)
        )
    await db.flush()


async def teams_of(
    db: AsyncSession, session_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[TeamBrief]]:
    teams: dict[uuid.UUID, list[TeamBrief]] = defaultdict(list)
    if not session_ids:
        return teams
    rows = await db.execute(
        select(session_team.c.session_id, TeamMember)
        .join(TeamMember, TeamMember.id == session_team.c.team_member_id)
        .where(session_team.c.session_id.in_(session_ids))
        .order_by(TeamMember.sort_order, TeamMember.name)
    )
    for session_id, member in rows:
        teams[session_id].append(TeamBrief.model_validate(member))
    return teams


async def uses_of(db: AsyncSession, member_id: uuid.UUID) -> int:
    sessions = await db.scalar(
        select(func.count())
        .select_from(session_team)
        .where(session_team.c.team_member_id == member_id)
    )
    payouts = await db.scalar(
        select(func.count()).select_from(MoneyEntry).where(MoneyEntry.team_member_id == member_id)
    )
    return (sessions or 0) + (payouts or 0)


async def team_reads(
    db: AsyncSession, people: list[TeamMember], month: tuple[dt.date, dt.date] | None
) -> list[TeamRead]:
    reads = [TeamRead.model_validate(person) for person in people]
    if month is None:
        return reads
    start, end = month
    begin = dt.datetime.combine(start, dt.time(), tzinfo=clock.LOCAL_TZ)
    finish = dt.datetime.combine(end, dt.time(), tzinfo=clock.LOCAL_TZ)
    ran = dict(
        (
            await db.execute(
                select(session_team.c.team_member_id, func.count())
                .join(ClassSession, ClassSession.id == session_team.c.session_id)
                .where(
                    ClassSession.starts_at >= begin.astimezone(dt.UTC),
                    ClassSession.starts_at < finish.astimezone(dt.UTC),
                    ClassSession.status != SessionStatus.CANCELLED,
                )
                .group_by(session_team.c.team_member_id)
            )
        ).all()
    )
    paid: dict[uuid.UUID, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for member_id, currency, total in await db.execute(
        select(MoneyEntry.team_member_id, MoneyEntry.currency, func.sum(MoneyEntry.amount))
        .where(
            MoneyEntry.team_member_id.is_not(None),
            MoneyEntry.kind == EntryKind.EXPENSE,
            MoneyEntry.book == Book.STUDIO,
            MoneyEntry.date >= start,
            MoneyEntry.date < end,
        )
        .group_by(MoneyEntry.team_member_id, MoneyEntry.currency)
    ):
        paid[member_id][currency] += Decimal(total or 0)
    for read in reads:
        read.sessions = ran.get(read.id, 0)
        read.payouts = [
            CurrencyAmount(currency=currency, amount=float(amount))
            for currency, amount in sorted(
                paid.get(read.id, {}).items(), key=lambda i: i[0] != "RSD"
            )
        ]
    return reads
