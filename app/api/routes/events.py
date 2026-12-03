"""
Events — team buildings and birthday parties: a session of an event
program with the booking of whoever ordered it, its advances (payments) and
its costs (expenses pointing at the session). See `app/services/events.py`.
"""

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import CurrentUser, MemberOnly, SessionDep, get_current_user
from app.api.routes.studio import sessions_between
from app.models.studio import ProgramKind
from app.schemas.studio import EventCreate, EventRead, EventResult
from app.services import events as service
from app.services import payments
from app.services import studio as studio_service
from app.services.money import unprocessable

router = APIRouter(
    prefix="/studio/events",
    tags=["studio: events"],
    dependencies=[Depends(get_current_user)],
)


@router.get("", response_model=list[EventRead])
async def list_events(
    db: SessionDep,
    start: dt.date | None = Query(default=None, alias="from", description="Belgrade day"),
    end: dt.date | None = Query(default=None, alias="to", description="Belgrade day, included"),
) -> list[EventRead]:
    """Oldest first. Without a range, every event."""
    if start is not None and end is not None and end < start:
        raise unprocessable("The range ends before it starts")
    found = await sessions_between(db, start, end, kind=ProgramKind.EVENT)
    return await service.event_reads(db, found)


@router.post(
    "",
    response_model=EventResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def create_event(
    payload: EventCreate, db: SessionDep, current_user: CurrentUser
) -> EventResult:
    """The session, the booking and the advance in one request."""
    found, entry, warning = await service.create(db, payload, current_user.id)
    return EventResult(
        event=await service.event_read(db, found), warning=warning, entry=payments.brief(entry)
    )


@router.get("/{session_id}", response_model=EventRead)
async def read_event(session_id: uuid.UUID, db: SessionDep) -> EventRead:
    found = await studio_service.get_session(db, session_id)
    program = await studio_service.get_program(db, found.program_id)
    if program.kind != ProgramKind.EVENT:
        raise unprocessable(f"{program.name} is not an event")
    return await service.event_read(db, found)
