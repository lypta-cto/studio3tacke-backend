"""
Events — team buildings and birthday parties: a session of an event
program with the booking of whoever ordered it, the people coming (the
booking's attendees, each a client profile), its advances (payments) and its
costs (expenses pointing at the session). See `app/services/events.py`.
"""

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import CurrentUser, MemberOnly, SessionDep, get_current_user
from app.api.routes.studio import sessions_between
from app.models.studio import ProgramKind
from app.schemas.auth import MessageResponse
from app.schemas.studio import EventCreate, EventRead, EventResult, EventUpdate, ParticipantsIn
from app.services import events as service
from app.services import payments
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
    """Oldest first, those still to schedule last. Without a range, every event."""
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
    """The session, the booking, the people and the advance in one request."""
    found, entry, warning = await service.create(db, payload, current_user.id)
    return EventResult(
        event=await service.event_read(db, found), warning=warning, entry=payments.brief(entry)
    )


@router.get("/{session_id}", response_model=EventRead)
async def read_event(session_id: uuid.UUID, db: SessionDep) -> EventRead:
    return await service.event_read(db, await service.get_event(db, session_id))


@router.patch("/{session_id}", response_model=EventResult, dependencies=[MemberOnly])
async def update_event(
    session_id: uuid.UUID, payload: EventUpdate, db: SessionDep, current_user: CurrentUser
) -> EventResult:
    """One edit for the whole event: the day, the length, the people, the
    price, who orders it, who runs it, the status (`EventUpdate`)."""
    found = await service.get_event(db, session_id)
    warning = await service.update(db, found, payload, current_user.id)
    return EventResult(event=await service.event_read(db, found), warning=warning)


@router.delete("/{session_id}", response_model=MessageResponse, dependencies=[MemberOnly])
async def delete_event(session_id: uuid.UUID, db: SessionDep) -> MessageResponse:
    """Only while no money hangs off it; cancel it otherwise."""
    await service.delete(db, await service.get_event(db, session_id))
    return MessageResponse(message="Event deleted")


@router.post(
    "/{session_id}/participants",
    response_model=EventResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MemberOnly],
)
async def add_participants(
    session_id: uuid.UUID, payload: ParticipantsIn, db: SessionDep
) -> EventResult:
    """People coming, by name or from the book; the seats grow to hold them.
    Take one off with `DELETE /studio/attendees/{id}` (the seat stays)."""
    found = await service.get_event(db, session_id)
    warning = await service.add_participants(db, found, payload.participants)
    return EventResult(event=await service.event_read(db, found), warning=warning)
