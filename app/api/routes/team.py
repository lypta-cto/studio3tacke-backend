"""
Team — Milica, Tijana, Stefan (seeded): who ran a session and who a payout
went to. Profiles, not accounts. Reading needs a session, writing `member`,
deleting `admin` and only while nothing points at them (set `active: false`
instead).
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select

from app.api.deps import AdminOnly, MemberOnly, SessionDep, get_current_user
from app.models.team import TeamMember
from app.schemas.auth import MessageResponse
from app.schemas.team import TeamCreate, TeamRead, TeamUpdate
from app.services import money as money_service
from app.services import team as service
from app.services.money import unprocessable

router = APIRouter(prefix="/team", tags=["team"], dependencies=[Depends(get_current_user)])


@router.get("", response_model=list[TeamRead])
async def list_team(
    db: SessionDep,
    include_inactive: bool = True,
    month: str | None = Query(
        default=None, description="YYYY-MM: adds sessions run and payouts that month"
    ),
) -> list[TeamRead]:
    people = await service.members(db, include_inactive)
    span = money_service.parse_month(month) if month else None
    return await service.team_reads(db, people, span)


@router.post(
    "", response_model=TeamRead, status_code=status.HTTP_201_CREATED, dependencies=[MemberOnly]
)
async def create_member(payload: TeamCreate, db: SessionDep) -> TeamRead:
    await service.ensure_team(db)
    fields = payload.model_dump(exclude_none=True)
    if "sort_order" not in fields:
        last = await db.scalar(select(func.max(TeamMember.sort_order)))
        fields["sort_order"] = (last or 0) + 1
    member = TeamMember(**fields)
    db.add(member)
    await db.flush()
    return TeamRead.model_validate(member)


@router.patch("/{member_id}", response_model=TeamRead, dependencies=[MemberOnly])
async def update_member(member_id: uuid.UUID, payload: TeamUpdate, db: SessionDep) -> TeamRead:
    member = await service.get_member(db, member_id)
    updates = payload.model_dump(exclude_unset=True)
    for field in ("name", "active"):
        if field in updates and updates[field] is None:
            raise unprocessable(f"{field.capitalize()} cannot be empty")
    for field, value in updates.items():
        setattr(member, field, value)
    await db.flush()
    return TeamRead.model_validate(member)


@router.delete("/{member_id}", response_model=MessageResponse, dependencies=[AdminOnly])
async def delete_member(member_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    member = await service.get_member(db, member_id)
    if await service.uses_of(db, member_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{member.name} ran sessions or was paid out — set them inactive instead",
        )
    await db.delete(member)
    return MessageResponse(message="Team member deleted")
