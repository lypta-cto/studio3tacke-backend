"""
Events v2, the way Milica runs them (transcript of 2026-12-03): "4U advance
for the team building — spent on supplies", "lunch, cash", "a birthday
advance 12 000, the day to be set in November", and who ran it. A team
building is created from its type alone, the company orders it, the people
are named (and become profiles), the price is per person or one sum, the
advance can be all they pay, costs come off it, and it is marked done.
"""

import pytest
from httpx import AsyncClient

from app.core.config import settings
from tests.test_money import book, entry, signed_in

PREFIX = settings.API_V1_PREFIX
EVENTS = f"{PREFIX}/studio/events"


@pytest.fixture
async def headers(client: AsyncClient) -> dict:
    return await signed_in(client)


async def call(client, headers, method: str, path: str, expect: int = 200, **body) -> dict:
    response = await client.request(
        method, f"{PREFIX}{path}", json=body if method != "GET" else None, headers=headers
    )
    assert response.status_code == expect, response.text
    return response.json()


async def new_event(client, headers, expect: int = 201, **body) -> dict:
    return await call(client, headers, "POST", "/studio/events", expect, **body)


async def edit(client, headers, event_id: str, expect: int = 200, **body) -> dict:
    return await call(client, headers, "PATCH", f"/studio/events/{event_id}", expect, **body)


async def test_a_team_building_from_start_to_done(client, headers):
    team = await call(client, headers, "GET", "/team")
    milica, tijana = team[0]["id"], team[1]["id"]

    # No program made first: the type is enough
    result = await new_event(
        client,
        headers,
        event_type="team_building",
        starts_at="2026-12-18T17:00:00",
        duration_minutes=180,
        name="4U d.o.o.",
        kind="company",
        email="hr@4u.rs",
        adults=12,
        adult_price=3500,
        team_ids=[milica, tijana],
        attendees=[{"name": "Ana Petrović"}, {"name": "Marko Ilić"}],
        needs_invoice=False,
        advance={"amount": 26250, "date": "2026-11-20"},
    )
    event = result["event"]
    session = event["session"]
    booking = event["booking"]
    assert session["program"]["name"] == "Team building"
    assert session["duration_minutes"] == 180
    assert session["ends_at"].startswith("2026-12-18T20:00")
    assert [m["name"] for m in session["team"]] == ["Milica", "Tijana"]
    # The company orders for its people: it is not one of the seats
    assert booking["client_kind"] == "company"
    assert booking["payer_attends"] is False
    assert booking["seats"] == 12
    assert event["agreed"] == 42000
    assert [a["name"] for a in booking["attendees"]] == ["Ana Petrović", "Marko Ilić"]
    # She said no invoice this time — the advance line follows
    assert booking["needs_invoice"] is False
    advance = await call(client, headers, "GET", f"/money/entries/{result['entry']['id']}")
    assert advance["needs_invoice"] is False
    assert event["payment"]["due"] == 42000 - 26250

    # The names typed one after another; more than the seats grows them
    more = [{"name": f"Guest {i}"} for i in range(11)]
    grown = await call(
        client,
        headers,
        "POST",
        f"/studio/events/{session['id']}/participants",
        201,
        participants=more,
    )
    assert grown["warning"] == "13 people now (was 12) — the total is 45 500 RSD"
    assert grown["event"]["booking"]["seats"] == 13
    assert grown["event"]["agreed"] == 45500

    # One of them did not come after all: the name goes, the seat stays
    guest = grown["event"]["booking"]["attendees"][-1]
    await call(client, headers, "DELETE", f"/studio/attendees/{guest['id']}")

    # Each one is a profile with the event in their history
    ana = grown["event"]["booking"]["attendees"][0]
    profile = await call(client, headers, "GET", f"/studio/clients/{ana['client_id']}")
    assert [(v["role"], v["program_name"]) for v in profile["history"]] == [
        ("attendee", "Team building")
    ]

    # Lunch for the team, paid from the jar — a cost of the event
    accounts, categories = await book(client, headers)
    await entry(
        client,
        headers,
        kind="expense",
        amount=6000,
        account_id=accounts["Cash jar"]["id"],
        category_id=categories["Food & coffee"]["id"],
        date="2026-12-18",
        session_id=session["id"],
    )

    # The rest, on the day, to the bank
    await call(
        client,
        headers,
        "POST",
        "/studio/payments",
        201,
        booking_id=booking["id"],
        account_id=accounts["Bank account"]["id"],
        date="2026-12-18",
    )

    # Done: everyone came
    done = await edit(client, headers, session["id"], status="done")
    event = done["event"]
    assert event["session"]["status"] == "done"
    assert event["booking"]["status"] == "attended"
    assert event["payment"]["status"] == "paid"
    assert event["money"] == [{"currency": "RSD", "income": 45500, "costs": 6000, "result": 39500}]
    assert event["session"]["attended"] == 13

    # A second team building lands on the same program
    second = await new_event(
        client, headers, event_type="team_building", name="Firma", kind="company", total=30000
    )
    assert second["event"]["session"]["program_id"] == session["program_id"]
    assert second["event"]["session"]["starts_at"] is None


async def test_a_birthday_with_the_day_to_be_set_and_the_advance_as_all(client, headers):
    # "rođendan avans uplaćen 12 000 — the day is set in November"
    result = await new_event(
        client,
        headers,
        event_type="birthday",
        title="Lena's 7th",
        duration_minutes=150,
        name="Ivana S.",
        payer_attends=False,
        children=10,
        attendees=[{"name": "Lena", "child": True}],
        advance={"amount": 12000},
    )
    event = result["event"]
    session = event["session"]
    assert session["starts_at"] is None
    assert session["duration_minutes"] == 150
    assert event["booking"]["adults"] == 0
    assert event["booking"]["children"] == 10
    assert event["payment"]["status"] == "no_price"
    assert event["booking"]["needs_invoice"] is False  # a person pays

    # The day is set: the length planned holds
    dated = await edit(client, headers, session["id"], starts_at="2026-11-14T12:00:00")
    assert dated["event"]["session"]["ends_at"].startswith("2026-11-14T14:30")
    assert dated["event"]["session"]["duration_minutes"] == 150
    # …and a longer party
    longer = await edit(client, headers, session["id"], duration_minutes=180)
    assert longer["event"]["session"]["ends_at"].startswith("2026-11-14T15:00")
    # Back to "to be set" remembers the length
    undated = await edit(client, headers, session["id"], starts_at=None)
    assert undated["event"]["session"]["duration_minutes"] == 180

    # The advance was all they pay
    settled = await edit(client, headers, session["id"], settled=True)
    assert settled["event"]["payment"]["status"] == "paid"
    assert settled["event"]["payment"]["paid"] == 12000
    assert len(settled["event"]["advances"]) == 1  # nothing deleted
    reopened = await edit(client, headers, session["id"], settled=False)
    assert reopened["event"]["payment"]["status"] == "no_price"

    # Done needs a date
    await edit(client, headers, session["id"], 422, status="done")


async def test_the_price_per_person_or_one_sum_and_who_orders_it(client, headers):
    result = await new_event(
        client,
        headers,
        event_type="team_building",
        starts_at="2026-12-20T10:00:00",
        name="Wrong Firm",
        kind="company",
        adults=10,
        adult_price=3000,
        advance={"amount": 10000},
    )
    event_id = result["event"]["session"]["id"]
    assert result["event"]["agreed"] == 30000
    line = result["entry"]["id"]
    assert (await call(client, headers, "GET", f"/money/entries/{line}"))["needs_invoice"] is True

    # One sum instead
    lump = await edit(client, headers, event_id, adult_price=None, child_price=None, total=25000)
    assert lump["event"]["agreed"] == 25000
    assert lump["event"]["booking"]["adult_price"] is None
    # More people at one sum: the total stays
    more = await edit(client, headers, event_id, adults=14)
    assert more["event"]["agreed"] == 25000
    # Back to per person
    per = await edit(client, headers, event_id, adult_price=2000)
    assert per["event"]["agreed"] == 28000
    # No price at all
    none = await edit(client, headers, event_id, adult_price=None, child_price=None, total=None)
    assert none["event"]["agreed"] is None
    assert none["event"]["payment"]["status"] == "no_price"

    # The wrong company was picked: the booking and its line move to the right one
    right = await edit(client, headers, event_id, name="Right Firm", kind="company")
    assert right["event"]["booking"]["client_name"] == "Right Firm"
    moved = await call(client, headers, "GET", f"/money/entries/{line}")
    assert moved["counterparty"] == "Right Firm"
    assert moved["client_id"] == right["event"]["booking"]["client_id"]

    # No invoice after all: the line follows
    plain = await edit(client, headers, event_id, needs_invoice=False)
    assert plain["event"]["booking"]["needs_invoice"] is False
    assert (await call(client, headers, "GET", f"/money/entries/{line}"))["needs_invoice"] is False

    # Kind, name, team in the same edit
    team = await call(client, headers, "GET", "/team")
    renamed = await edit(
        client,
        headers,
        event_id,
        event_type="other",
        title="Christmas party",
        team_ids=[team[2]["id"]],
    )
    assert renamed["event"]["event_type"] == "other"
    assert renamed["event"]["session"]["title"] == "Christmas party"
    assert [m["name"] for m in renamed["event"]["session"]["team"]] == ["Stefan"]


async def test_an_edit_leaves_a_line_set_apart_in_money(client, headers):
    """The edit sheet sends "needs invoice" every time: the lines follow a
    change of it, not every save — a line she set apart in Money stays."""
    result = await new_event(
        client,
        headers,
        event_type="team_building",
        starts_at="2026-12-21T10:00:00",
        name="Firm",
        kind="company",
        adults=10,
        adult_price=3000,
        advance={"amount": 10000},
    )
    event_id = result["event"]["session"]["id"]
    cash = await call(
        client,
        headers,
        "POST",
        "/studio/payments",
        201,
        booking_id=result["event"]["booking"]["id"],
        amount=5000,
    )
    cash_id = cash["entry"]["id"]
    # Paid in cash, no invoice for this one
    await call(client, headers, "PATCH", f"/money/entries/{cash_id}", needs_invoice=False)

    await edit(client, headers, event_id, needs_invoice=True, note="Lunch at one")
    assert (await call(client, headers, "GET", f"/money/entries/{cash_id}"))[
        "needs_invoice"
    ] is False
    advance = result["entry"]["id"]
    assert (await call(client, headers, "GET", f"/money/entries/{advance}"))[
        "needs_invoice"
    ] is True

    # A person ordered it after all (nothing set on the event): the lines follow
    person = await new_event(
        client,
        headers,
        event_type="other",
        name="Wrong Firm",
        kind="company",
        adults=4,
        total=8000,
        advance={"amount": 2000},
    )
    line = person["entry"]["id"]
    assert (await call(client, headers, "GET", f"/money/entries/{line}"))["needs_invoice"] is True
    await edit(client, headers, person["event"]["session"]["id"], name="Ana", kind="person")
    assert (await call(client, headers, "GET", f"/money/entries/{line}"))["needs_invoice"] is False


async def test_cancel_open_again_and_delete(client, headers):
    kept = await new_event(
        client,
        headers,
        event_type="birthday",
        starts_at="2026-12-12T11:00:00",
        name="Jovana",
        total=20000,
        advance={"amount": 5000},
    )
    event_id = kept["event"]["session"]["id"]
    cancelled = await edit(client, headers, event_id, status="cancelled")
    assert cancelled["event"]["session"]["status"] == "cancelled"
    assert cancelled["event"]["booking"]["status"] == "cancelled"
    assert "Jovana (5 000 RSD)" in cancelled["warning"]
    # The advance kept is still income
    assert cancelled["event"]["money"][0]["income"] == 5000
    # Money hangs off it: it can only be cancelled
    await call(client, headers, "DELETE", f"/studio/events/{event_id}", 409)

    planned = await edit(client, headers, event_id, status="planned")
    assert planned["event"]["session"]["status"] == "planned"
    assert planned["event"]["booking"]["status"] == "booked"

    # Done, then open again
    done = await edit(client, headers, event_id, status="done")
    assert done["event"]["booking"]["status"] == "attended"
    again = await edit(client, headers, event_id, status="planned")
    assert again["event"]["booking"]["status"] == "booked"

    # Made by mistake, nothing paid: it goes
    mistake = await new_event(client, headers, event_type="other", name="Nobody")
    mistake_id = mistake["event"]["session"]["id"]
    await call(client, headers, "DELETE", f"/studio/events/{mistake_id}")
    await call(client, headers, "GET", f"/studio/events/{mistake_id}", 404)


async def test_an_event_program_must_be_an_event(client, headers):
    wheel = await call(
        client, headers, "POST", "/studio/programs", 201, name="Wheel", kind="workshop"
    )
    await new_event(client, headers, 422, program_id=wheel["id"], name="Ana")
    # A session that is not an event is not read as one
    session = await call(
        client,
        headers,
        "POST",
        "/studio/sessions",
        201,
        program_id=wheel["id"],
        starts_at="2026-12-10T18:00:00",
    )
    await edit(client, headers, session["id"], 422, title="x")
