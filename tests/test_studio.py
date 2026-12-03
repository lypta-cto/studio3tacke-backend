"""
Studio — programs, sessions, clients and bookings the way the studio
runs: a one-off workshop at ~4000 RSD with eight places, a course that meets
every Tuesday at 18:00, people who come once and regulars who come back, and
a payment that becomes a line in Money's cash jar.
"""

import pytest
from httpx import AsyncClient

from app.core import clock
from app.core.config import settings
from app.models.user import Role
from tests.test_money import signed_in

PREFIX = settings.API_V1_PREFIX
STUDIO = f"{PREFIX}/studio"
MONEY = f"{PREFIX}/money"


async def program(client: AsyncClient, headers: dict, expect: int = 201, **fields) -> dict:
    body = {"name": "Wheel throwing", "kind": "workshop", "price": 4000, "capacity": 8}
    body.update(fields)
    response = await client.post(f"{STUDIO}/programs", json=body, headers=headers)
    assert response.status_code == expect, response.text
    return response.json()


async def new_session(
    client: AsyncClient, headers: dict, program_id: str, starts_at: str, expect: int = 201, **f
) -> dict:
    response = await client.post(
        f"{STUDIO}/sessions",
        json={"program_id": program_id, "starts_at": starts_at, **f},
        headers=headers,
    )
    assert response.status_code == expect, response.text
    return response.json()


async def book(
    client: AsyncClient, headers: dict, session_id: str, expect: int = 201, **fields
) -> dict:
    response = await client.post(
        f"{STUDIO}/sessions/{session_id}/bookings", json=fields, headers=headers
    )
    assert response.status_code == expect, response.text
    return response.json()


async def set_status(client: AsyncClient, headers: dict, booking_id: str, value: str) -> dict:
    response = await client.patch(
        f"{STUDIO}/bookings/{booking_id}", json={"status": value}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["booking"]


@pytest.fixture
async def headers(client: AsyncClient) -> dict:
    return await signed_in(client)


# --- Programs -------------------------------------------------------------------


async def test_a_program_carries_the_defaults_and_counts_its_sessions(client, headers):
    wheel = await program(client, headers, duration_minutes=150, color="orange")
    assert wheel["price"] == 4000
    assert wheel["currency"] == "RSD"
    assert wheel["session_count"] == 0
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    assert course["sort_order"] > wheel["sort_order"]

    await new_session(client, headers, wheel["id"], "2026-11-12T18:00:00")
    await new_session(client, headers, wheel["id"], "2030-01-10T18:00:00")

    listed = {
        p["name"]: p for p in (await client.get(f"{STUDIO}/programs", headers=headers)).json()
    }
    assert listed["Wheel throwing"]["session_count"] == 2
    assert listed["Wheel throwing"]["upcoming_count"] == 1
    assert listed["Wheel throwing"]["last_session"].startswith("2026-11-12T18:00:00")
    assert listed["Ceramics course"]["session_count"] == 0


async def test_a_program_with_sessions_is_archived_not_deleted(client, session, headers):
    admin = await signed_in(client, session, Role.ADMIN, email="luka@example.com")
    wheel = await program(client, headers)
    await new_session(client, headers, wheel["id"], "2026-11-12T18:00:00")

    response = await client.delete(f"{STUDIO}/programs/{wheel['id']}", headers=headers)
    assert response.status_code == 403  # a member does not delete programs
    response = await client.delete(f"{STUDIO}/programs/{wheel['id']}", headers=admin)
    assert response.status_code == 409
    assert "1 session" in response.json()["detail"]

    response = await client.patch(
        f"{STUDIO}/programs/{wheel['id']}", json={"archived": True}, headers=headers
    )
    assert response.json()["archived"] is True
    # An archived program takes no new sessions
    await new_session(client, headers, wheel["id"], "2026-12-12T18:00:00", expect=422)

    unused = await program(client, headers, name="Glazing")
    response = await client.delete(f"{STUDIO}/programs/{unused['id']}", headers=admin)
    assert response.status_code == 200


# --- Sessions -------------------------------------------------------------------


async def test_a_session_is_on_belgrades_clock_and_ends_after_the_programs_length(client, headers):
    wheel = await program(client, headers, duration_minutes=150)

    # No offset: Belgrade's 18:00, which is 17:00 UTC in winter
    body = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00", led_by="Tijana")
    assert body["starts_at"] == "2026-12-10T18:00:00+01:00"
    assert body["ends_at"] == "2026-12-10T20:30:00+01:00"
    assert body["effective_capacity"] == 8
    assert body["capacity"] is None
    assert body["program"]["name"] == "Wheel throwing"
    assert body["status"] == "planned"

    # The same moment written in UTC is the same session time
    body = await new_session(client, headers, wheel["id"], "2026-12-11T17:00:00Z", capacity=4)
    assert body["starts_at"] == "2026-12-11T18:00:00+01:00"
    assert body["effective_capacity"] == 4

    await new_session(
        client,
        headers,
        wheel["id"],
        "2026-12-12T18:00:00",
        ends_at="2026-12-12T17:00:00",
        expect=422,
    )

    # A length of its own: a 90-minute kids' class from the same program
    body = await new_session(
        client, headers, wheel["id"], "2026-12-13T11:00:00", duration_minutes=90
    )
    assert body["ends_at"] == "2026-12-13T12:30:00+01:00"

    leaders = (await client.get(f"{STUDIO}/leaders", headers=headers)).json()
    assert leaders[:3] == ["Milica", "Tijana", "Stefan"]


async def test_moving_a_session_keeps_its_length(client, headers):
    wheel = await program(client, headers, duration_minutes=120)
    body = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")

    response = await client.patch(
        f"{STUDIO}/sessions/{body['id']}",
        json={"starts_at": "2026-12-10T19:30:00", "status": "cancelled"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    moved = response.json()
    assert moved["starts_at"] == "2026-12-10T19:30:00+01:00"
    assert moved["ends_at"] == "2026-12-10T21:30:00+01:00"
    assert moved["status"] == "cancelled"


async def test_a_course_schedule_is_made_at_once_and_keeps_its_hour_across_summer_time(
    client, headers
):
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)

    # Tuesdays and Thursdays from Tue 2 Mar 2027, six sessions
    response = await client.post(
        f"{STUDIO}/sessions/series",
        json={
            "program_id": course["id"],
            "starts_at": "2027-03-02T18:00:00",
            "count": 6,
            "weekdays": [1, 3],
            "led_by": "Milica",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    starts = [s["starts_at"] for s in response.json()]
    assert starts == [
        "2027-03-02T18:00:00+01:00",
        "2027-03-04T18:00:00+01:00",
        "2027-03-09T18:00:00+01:00",
        "2027-03-11T18:00:00+01:00",
        "2027-03-16T18:00:00+01:00",
        "2027-03-18T18:00:00+01:00",
    ]
    assert {s["led_by"] for s in response.json()} == {"Milica"}

    # Weekly from the first one's weekday, through the clocks going forward (28 Mar)
    response = await client.post(
        f"{STUDIO}/sessions/series",
        json={"program_id": course["id"], "starts_at": "2027-03-23T18:00:00", "count": 3},
        headers=headers,
    )
    assert [s["starts_at"] for s in response.json()] == [
        "2027-03-23T18:00:00+01:00",
        "2027-03-30T18:00:00+02:00",
        "2027-04-06T18:00:00+02:00",
    ]

    # Every second week
    response = await client.post(
        f"{STUDIO}/sessions/series",
        json={
            "program_id": course["id"],
            "starts_at": "2027-05-04T10:00:00",
            "count": 2,
            "every_weeks": 2,
        },
        headers=headers,
    )
    assert [s["starts_at"][:10] for s in response.json()] == ["2027-05-04", "2027-05-18"]

    listed = await client.get(
        f"{STUDIO}/sessions",
        params={"program_id": course["id"], "from": "2027-03-01", "to": "2027-03-31"},
        headers=headers,
    )
    assert len(listed.json()) == 8


async def test_a_session_with_bookings_is_cancelled_not_deleted(client, headers):
    wheel = await program(client, headers)
    body = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")
    await book(client, headers, body["id"], name="Lara")

    response = await client.delete(f"{STUDIO}/sessions/{body['id']}", headers=headers)
    assert response.status_code == 409

    empty = await new_session(client, headers, wheel["id"], "2026-12-11T18:00:00")
    response = await client.delete(f"{STUDIO}/sessions/{empty['id']}", headers=headers)
    assert response.status_code == 200


# --- Bookings -------------------------------------------------------------------


async def test_booking_someone_new_makes_their_profile_and_once_is_enough(client, headers):
    wheel = await program(client, headers)
    body = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")

    result = await book(client, headers, body["id"], name="  Lara Kovač ", phone="064 123")
    booking = result["booking"]
    assert booking["client_name"] == "Lara Kovač"
    assert booking["status"] == "booked"
    assert booking["adult_price"] == 4000  # the program's
    assert booking["total"] == 4000
    assert booking["paid"] is False
    assert result["warning"] is None

    lara = booking["client_id"]
    profile = (await client.get(f"{STUDIO}/clients/{lara}", headers=headers)).json()
    assert profile["phone"] == "064 123"

    # The same person twice on one session is refused
    response = await client.post(
        f"{STUDIO}/sessions/{body['id']}/bookings", json={"client_id": lara}, headers=headers
    )
    assert response.status_code == 409
    assert "Lara Kovač" in response.json()["detail"]

    # Neither someone nor a name: nothing to book
    await book(client, headers, body["id"], expect=422)


async def test_over_capacity_is_a_warning_not_a_wall(client, headers):
    wheel = await program(client, headers, capacity=2)
    body = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")

    assert (await book(client, headers, body["id"], name="Ana"))["warning"] is None
    assert (await book(client, headers, body["id"], name="Maja"))["warning"] is None
    third = await book(client, headers, body["id"], name="Jelena")  # the roster is A–Z
    assert third["warning"] == "Over capacity: 3 people for 2 places"

    detail = (await client.get(f"{STUDIO}/sessions/{body['id']}", headers=headers)).json()
    assert detail["taken"] == 3
    assert [b["client_name"] for b in detail["bookings"]] == ["Ana", "Jelena", "Maja"]

    # A cancellation frees the place
    await set_status(client, headers, third["booking"]["id"], "cancelled")
    detail = (await client.get(f"{STUDIO}/sessions/{body['id']}", headers=headers)).json()
    assert detail["taken"] == 2


async def test_a_cancelled_session_takes_no_bookings(client, headers):
    wheel = await program(client, headers)
    body = await new_session(
        client, headers, wheel["id"], "2026-12-10T18:00:00", status="cancelled"
    )
    await book(client, headers, body["id"], name="Ana", expect=422)


async def test_everyone_still_booked_is_marked_attended_at_once(client, headers):
    wheel = await program(client, headers)
    body = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    for name in ("Ana", "Maja", "Jelena"):
        await book(client, headers, body["id"], name=name)
    detail = (await client.get(f"{STUDIO}/sessions/{body['id']}", headers=headers)).json()
    maja = next(b for b in detail["bookings"] if b["client_name"] == "Maja")
    await set_status(client, headers, maja["id"], "no_show")

    response = await client.post(f"{STUDIO}/sessions/{body['id']}/attended", headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["changed"] == 2
    assert result["session"]["status"] == "done"
    assert [b["status"] for b in result["session"]["bookings"]] == [
        "attended",
        "attended",
        "no_show",
    ]
    assert result["session"]["attended"] == 2
    assert result["session"]["no_show"] == 1
    assert result["session"]["unpaid"] == 2


# --- Paid → Money --------------------------------------------------------------------


async def test_marking_paid_writes_the_income_line_in_money(client, headers):
    wheel = await program(client, headers, price=3500)
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    workshop = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    lesson = await new_session(client, headers, course["id"], "2026-11-24T18:00:00")

    lara = (await book(client, headers, workshop["id"], name="Lara"))["booking"]
    response = await client.post(f"{STUDIO}/bookings/{lara['id']}/pay", json={}, headers=headers)
    assert response.status_code == 200, response.text
    paid = response.json()["booking"]
    assert paid["paid"] is True
    assert response.json()["message"] == "Added to Money"

    entry = (await client.get(f"{MONEY}/entries/{paid['money_entry_id']}", headers=headers)).json()
    accounts = {
        a["id"]: a["name"] for a in (await client.get(f"{MONEY}/accounts", headers=headers)).json()
    }
    categories = {
        c["id"]: c["name"]
        for c in (await client.get(f"{MONEY}/categories", headers=headers)).json()
    }
    assert entry["kind"] == "income"
    assert entry["amount"] == 3500
    assert entry["currency"] == "RSD"
    # Today, like every payment (not the session's day, as the first version did)
    assert entry["date"] == clock.today().isoformat()
    assert entry["counterparty"] == "Lara"
    assert accounts[entry["account_id"]] == "Cash jar"
    assert categories[entry["category_id"]] == "Workshop"
    assert "Wheel throwing" in entry["note"]

    # A course lands in Course, into the account named, with the amount given
    bank = next(a for a, name in accounts.items() if name == "Bank account")
    marko = (await book(client, headers, lesson["id"], name="Marko"))["booking"]
    response = await client.post(
        f"{STUDIO}/bookings/{marko['id']}/pay",
        json={"amount": 8000, "account_id": bank, "date": "2026-11-25"},
        headers=headers,
    )
    entry = (
        await client.get(
            f"{MONEY}/entries/{response.json()['booking']['money_entry_id']}", headers=headers
        )
    ).json()
    assert categories[entry["category_id"]] == "Course"
    assert entry["account_id"] == bank
    assert entry["amount"] == 8000
    assert entry["date"] == "2026-11-25"

    # Twice is refused
    response = await client.post(f"{STUDIO}/bookings/{lara['id']}/pay", json={}, headers=headers)
    assert response.status_code == 409

    # The month in Money counts it (Lara's line is today's)
    month = (
        await client.get(f"{MONEY}/summary", params={"month": "2026-11"}, headers=headers)
    ).json()
    assert next(t for t in month["totals"] if t["currency"] == "RSD")["income"] == 8000


async def test_unmarking_paid_deletes_the_line_it_wrote(client, headers):
    wheel = await program(client, headers)
    body = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    lara = (await book(client, headers, body["id"], name="Lara"))["booking"]
    paid = (
        await client.post(f"{STUDIO}/bookings/{lara['id']}/pay", json={}, headers=headers)
    ).json()["booking"]
    entry_id = paid["money_entry_id"]

    # While the line exists the booking stays on the roster; a new price
    # leaves it overpaid, not unpaid
    response = await client.patch(
        f"{STUDIO}/bookings/{lara['id']}", json={"adult_price": 3000}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["booking"]["payment"]["due"] == -1000
    assert response.json()["booking"]["paid"] is True
    response = await client.delete(f"{STUDIO}/bookings/{lara['id']}", headers=headers)
    assert response.status_code == 409

    response = await client.delete(f"{STUDIO}/bookings/{lara['id']}/pay", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["booking"]["paid"] is False
    assert response.json()["booking"]["money_entry_id"] is None
    assert "deleted" in response.json()["message"]
    assert (await client.get(f"{MONEY}/entries/{entry_id}", headers=headers)).status_code == 404


async def test_a_line_deleted_in_money_makes_the_booking_unpaid_again(client, headers):
    """Paid is worked out from the lines: the book is the truth."""
    wheel = await program(client, headers)
    body = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    lara = (await book(client, headers, body["id"], name="Lara"))["booking"]
    paid = (
        await client.post(f"{STUDIO}/bookings/{lara['id']}/pay", json={}, headers=headers)
    ).json()["booking"]

    await client.delete(f"{MONEY}/entries/{paid['money_entry_id']}", headers=headers)
    detail = (await client.get(f"{STUDIO}/sessions/{body['id']}", headers=headers)).json()
    assert detail["bookings"][0]["paid"] is False
    assert detail["bookings"][0]["payment"]["status"] == "unpaid"
    assert detail["bookings"][0]["money_entry_id"] is None


async def test_paid_without_a_price_or_without_a_line(client, headers):
    free = await program(client, headers, name="Open studio", price=None)
    body = await new_session(client, headers, free["id"], "2026-11-20T18:00:00")
    ana = (await book(client, headers, body["id"], name="Ana"))["booking"]
    assert ana["adult_price"] is None
    assert ana["total"] is None

    response = await client.post(f"{STUDIO}/bookings/{ana['id']}/pay", json={}, headers=headers)
    assert response.status_code == 422
    assert "price" in response.json()["detail"]

    # Paid with a voucher already in the book: paid, no new line
    response = await client.post(
        f"{STUDIO}/bookings/{ana['id']}/pay", json={"record": False}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["booking"]["paid"] is True
    assert response.json()["booking"]["money_entry_id"] is None
    # …and taking someone off a session is allowed when no line hangs off it
    response = await client.delete(f"{STUDIO}/bookings/{ana['id']}", headers=headers)
    assert response.status_code == 200


# --- Clients and their stats -----------------------------------------------------


async def test_visits_last_visit_and_regulars_come_from_the_bookings(client, headers):
    wheel = await program(client, headers, price=4000)
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    dates = ["2026-09-10T18:00:00", "2026-10-08T18:00:00", "2026-11-12T18:00:00"]
    sessions = [await new_session(client, headers, wheel["id"], d) for d in dates]
    lesson = await new_session(client, headers, course["id"], "2026-11-24T18:00:00")
    ahead = await new_session(client, headers, wheel["id"], "2030-01-10T18:00:00")

    lara = (await book(client, headers, sessions[0]["id"], name="Lara"))["booking"]
    lara_id = lara["client_id"]
    await set_status(client, headers, lara["id"], "attended")
    second = (await book(client, headers, sessions[1]["id"], client_id=lara_id))["booking"]
    await set_status(client, headers, second["id"], "attended")
    await client.post(f"{STUDIO}/bookings/{second['id']}/pay", json={}, headers=headers)
    third = (await book(client, headers, lesson["id"], client_id=lara_id))["booking"]
    await set_status(client, headers, third["id"], "attended")
    await book(client, headers, ahead["id"], client_id=lara_id)

    maja = (await book(client, headers, sessions[2]["id"], name="Maja"))["booking"]
    await set_status(client, headers, maja["id"], "no_show")
    await client.post(
        f"{STUDIO}/clients",
        json={"name": "Zoran", "tags": ["Kids", " kids", ""]},
        headers=headers,
    )

    profile = (await client.get(f"{STUDIO}/clients/{lara_id}", headers=headers)).json()
    stats = profile["stats"]
    assert stats["visits"] == 3
    assert stats["regular"] is True
    assert stats["bookings"] == 4
    assert stats["no_shows"] == 0
    assert stats["first_visit"] == "2026-09-10T18:00:00+02:00"
    assert stats["last_visit"] == "2026-11-24T18:00:00+01:00"
    assert stats["upcoming"] == 1
    assert stats["next_session"] == "2030-01-10T18:00:00+01:00"
    assert stats["programs"] == ["Wheel throwing", "Ceramics course"]
    assert stats["paid"] == [{"currency": "RSD", "amount": 4000}]
    assert [v["starts_at"][:10] for v in profile["history"]] == [
        "2030-01-10",
        "2026-11-24",
        "2026-10-08",
        "2026-09-10",
    ]

    listed = (await client.get(f"{STUDIO}/clients", headers=headers)).json()
    assert [p["name"] for p in listed] == ["Lara", "Maja", "Zoran"]  # by last visit
    maja_row = next(p for p in listed if p["name"] == "Maja")
    assert maja_row["stats"]["visits"] == 0
    assert maja_row["stats"]["no_shows"] == 1
    assert maja_row["stats"]["regular"] is False
    assert next(p for p in listed if p["name"] == "Zoran")["tags"] == ["kids"]

    by_name = await client.get(f"{STUDIO}/clients", params={"sort": "name"}, headers=headers)
    assert [p["name"] for p in by_name.json()] == ["Lara", "Maja", "Zoran"]
    found = await client.get(f"{STUDIO}/clients", params={"q": "kid"}, headers=headers)
    assert [p["name"] for p in found.json()] == ["Zoran"]
    assert (await client.get(f"{STUDIO}/tags", headers=headers)).json() == ["kids"]

    # The roster shows who is a regular
    roster = (await client.get(f"{STUDIO}/sessions/{ahead['id']}", headers=headers)).json()
    assert roster["bookings"][0]["client_regular"] is True
    assert roster["bookings"][0]["client_visits"] == 3


async def test_someone_with_visits_is_archived_not_deleted(client, session, headers):
    admin = await signed_in(client, session, Role.ADMIN, email="luka@example.com")
    wheel = await program(client, headers)
    body = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    lara = (await book(client, headers, body["id"], name="Lara"))["booking"]["client_id"]

    response = await client.delete(f"{STUDIO}/clients/{lara}", headers=headers)
    assert response.status_code == 403
    response = await client.delete(f"{STUDIO}/clients/{lara}", headers=admin)
    assert response.status_code == 409

    response = await client.patch(
        f"{STUDIO}/clients/{lara}",
        json={"archived": True, "instagram": "https://instagram.com/lara.k/"},
        headers=headers,
    )
    assert response.json()["instagram"] == "lara.k"
    listed = (await client.get(f"{STUDIO}/clients", headers=headers)).json()
    assert listed == []
    listed = await client.get(
        f"{STUDIO}/clients", params={"include_archived": True}, headers=headers
    )
    assert len(listed.json()) == 1


# --- The agenda ------------------------------------------------------------------------


async def test_the_overview_adds_up_the_week(client, headers):
    wheel = await program(client, headers, capacity=8)
    first = await new_session(client, headers, wheel["id"], "2026-12-07T18:00:00")
    second = await new_session(client, headers, wheel["id"], "2026-12-09T18:00:00", capacity=6)
    await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00", status="cancelled")
    await new_session(client, headers, wheel["id"], "2026-12-14T18:00:00")  # next week

    for name in ("Ana", "Maja"):
        await book(client, headers, first["id"], name=name)
    await book(client, headers, second["id"], name="Jelena")
    await client.post(f"{STUDIO}/sessions/{first['id']}/attended", headers=headers)

    response = await client.get(
        f"{STUDIO}/overview", params={"from": "2026-12-07", "to": "2026-12-13"}, headers=headers
    )
    assert response.status_code == 200, response.text
    week = response.json()
    assert len(week["sessions"]) == 3  # the cancelled one is listed…
    assert week["session_count"] == 2  # …but not counted
    assert week["taken"] == 3
    assert week["capacity"] == 14
    assert week["unpaid"] == 2
    assert week["sessions"][0]["taken"] == 2

    response = await client.get(
        f"{STUDIO}/overview", params={"from": "2026-12-13", "to": "2026-12-07"}, headers=headers
    )
    assert response.status_code == 422


# --- Who may do what ------------------------------------------------------------------


async def test_reading_needs_a_session(client):
    for path in ("/programs", "/sessions", "/overview", "/clients", "/leaders", "/tags"):
        response = await client.get(f"{STUDIO}{path}")
        assert response.status_code == 401, path


async def test_a_viewer_reads_but_does_not_write(client, session, headers):
    viewer = await signed_in(client, session, Role.VIEWER, email="viewer@example.com")
    wheel = await program(client, headers)
    body = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")

    assert (await client.get(f"{STUDIO}/overview", headers=viewer)).status_code == 200
    assert (await client.get(f"{STUDIO}/sessions/{body['id']}", headers=viewer)).status_code == 200
    await program(client, viewer, expect=403)
    await book(client, viewer, body["id"], name="Ana", expect=403)
    response = await client.post(f"{STUDIO}/clients", json={"name": "Ana"}, headers=viewer)
    assert response.status_code == 403
