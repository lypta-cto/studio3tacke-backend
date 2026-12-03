"""
The v1 domain, the way the studio actually runs: "Jovana came with 3 friends
and 2 kids, 10% off, paid at once"; "7 booked, one couldn't come, we refunded
her 4 000"; "moved from 12 Oct to 9 Nov"; a course block of 4 classes with a
make-up; a team building with an advance and clay bought from it; a voucher
sold in November and used in December; mugs sold at a concept store; the jar
counted and 500 missing; the shop's money kept in its own book.
"""

import pytest
from httpx import AsyncClient

from app.core.config import settings
from tests.test_money import account_row, book, entry, signed_in, summary, totals
from tests.test_studio import new_session, program

PREFIX = settings.API_V1_PREFIX
STUDIO = f"{PREFIX}/studio"
MONEY = f"{PREFIX}/money"


@pytest.fixture
async def headers(client: AsyncClient) -> dict:
    return await signed_in(client)


async def post(client: AsyncClient, headers: dict, path: str, expect: int = 201, **body) -> dict:
    response = await client.post(f"{STUDIO}{path}", json=body, headers=headers)
    assert response.status_code == expect, response.text
    return response.json()


async def get(client: AsyncClient, headers: dict, path: str, **params) -> dict:
    response = await client.get(f"{PREFIX}{path}", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def names_of(client: AsyncClient, headers: dict, path: str) -> dict:
    """Accounts or categories by id → name."""
    return {row["id"]: row["name"] for row in await get(client, headers, path)}


# --- Group bookings --------------------------------------------------------------------


async def test_a_group_booking_with_adult_and_child_prices_a_discount_and_a_payment(
    client, headers
):
    wheel = await program(client, headers, price=4000, child_price=2500, capacity=10)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")

    result = await post(
        client,
        headers,
        f"/sessions/{found['id']}/bookings",
        name="Jovana",
        adults=3,
        children=2,
        discount_percent=10,
        attendees=[{"name": "Mila", "child": True}, {"name": "Ivana"}],
        payment={},
    )
    booking = result["booking"]
    assert booking["seats"] == 5
    assert booking["subtotal"] == 3 * 4000 + 2 * 2500
    assert booking["total"] == 15300  # 17 000 − 10%
    assert booking["payment"] == {
        "total": 15300,
        "paid": 15300,
        "refunded": 0,
        "vouchers": 0,
        "due": 0,
        "status": "paid",
    }
    assert booking["paid"] is True
    assert [a["name"] for a in booking["attendees"]] == ["Mila", "Ivana"]
    assert result["entry"]["amount"] == 15300
    categories = await names_of(client, headers, "/money/categories")
    assert categories[result["entry"]["category_id"]] == "Workshop"

    detail = await get(client, headers, f"/studio/sessions/{found['id']}")
    assert detail["taken"] == 5
    assert detail["booking_count"] == 1
    assert detail["money"] == [{"currency": "RSD", "income": 15300, "costs": 0, "result": 15300}]

    # A total with seat prices is a discount on them…
    four = await post(
        client, headers, f"/sessions/{found['id']}/bookings", name="Sara", adults=4, total=14000
    )
    assert four["booking"]["adult_price"] == 4000
    assert four["booking"]["discount_amount"] == 2000
    assert four["warning"] is None
    # …and above them it raises the price per seat
    nina = await post(
        client,
        headers,
        f"/sessions/{found['id']}/bookings",
        name="Nina",
        adults=1,
        total=5000,
        adult_price=4000,
    )
    assert (nina["booking"]["adult_price"], nina["booking"]["total"]) == (5000, 5000)
    assert nina["booking"]["discount_amount"] is None
    # Named people must fit the seats
    response = await client.post(
        f"{STUDIO}/sessions/{found['id']}/bookings",
        json={"name": "Teodora", "adults": 1, "attendees": [{"name": "Extra"}]},
        headers=headers,
    )
    assert response.status_code == 422
    assert "seat" in response.json()["detail"]

    # Over capacity is said, not refused
    over = await post(client, headers, f"/sessions/{found['id']}/bookings", name="Una", adults=2)
    assert over["warning"] == "Over capacity: 12 people for 10 places"

    # A part payment leaves the rest due
    part = await post(
        client,
        headers,
        f"/sessions/{found['id']}/bookings",
        name="Petra",
        adults=2,
        payment={"amount": 3000},
    )
    assert part["booking"]["payment"]["status"] == "partly_paid"
    assert part["booking"]["payment"]["due"] == 5000
    rest = await post(client, headers, "/payments", booking_id=part["booking"]["id"])
    assert rest["entry"]["amount"] == 5000
    assert rest["payment"]["status"] == "paid"
    await post(client, headers, "/payments", booking_id=part["booking"]["id"], expect=422)


async def test_an_event_at_one_price_is_a_lump_sum(client, headers):
    party = await program(
        client, headers, name="Birthday", kind="event", event_type="birthday", price=None
    )
    assert party["event_type"] == "birthday"
    found = await new_session(client, headers, party["id"], "2026-12-12T12:00:00")
    result = await post(
        client,
        headers,
        f"/sessions/{found['id']}/bookings",
        name="Mama Jelena",
        payer_attends=False,
        adults=0,
        children=10,
        total=30000,
    )
    booking = result["booking"]
    assert booking["adult_price"] is None
    assert booking["total"] == 30000
    assert booking["payer_attends"] is False
    assert booking["seats"] == 10


async def test_moving_a_booking_keeps_its_money_in_the_month_it_was_paid(client, headers):
    wheel = await program(client, headers, price=4000)
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    october = await new_session(client, headers, wheel["id"], "2026-10-12T18:00:00")
    november = await new_session(client, headers, wheel["id"], "2026-11-09T18:00:00")
    lesson = await new_session(client, headers, course["id"], "2026-11-10T18:00:00")

    booking = (
        await post(
            client,
            headers,
            f"/sessions/{october['id']}/bookings",
            name="Lara",
            payment={"date": "2026-10-01"},
        )
    )["booking"]

    moved = await post(
        client,
        headers,
        f"/bookings/{booking['id']}/move",
        expect=200,
        session_id=november["id"],
        note="She was sick",
    )
    assert moved["booking"]["session_id"] == november["id"]
    [move] = moved["booking"]["moves"]
    assert move["from_starts_at"] == "2026-10-12T18:00:00+02:00"
    assert move["to_starts_at"] == "2026-11-09T18:00:00+01:00"
    assert moved["booking"]["payment"]["status"] == "paid"

    assert totals(await summary(client, headers, "2026-10"))["income"] == 4000
    assert totals(await summary(client, headers, "2026-11"))["income"] == 0

    # Not onto a course, not back where it is, not once it happened
    await post(
        client,
        headers,
        f"/bookings/{booking['id']}/move",
        expect=422,
        session_id=lesson["id"],
    )
    await post(
        client,
        headers,
        f"/bookings/{booking['id']}/move",
        expect=422,
        session_id=november["id"],
    )

    profile = await get(client, headers, f"/studio/clients/{booking['client_id']}")
    assert profile["stats"]["moved"] == 1


async def test_moving_a_session_with_people_on_it_remembers_where_it_was(client, headers):
    wheel = await program(client, headers)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")
    await post(client, headers, f"/sessions/{found['id']}/bookings", name="Ana")

    response = await client.patch(
        f"{STUDIO}/sessions/{found['id']}",
        json={"starts_at": "2026-12-17T18:00:00"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["rescheduled_from"] == "2026-12-10T18:00:00+01:00"
    assert response.json()["ends_at"] == "2026-12-17T20:00:00+01:00"

    response = await client.patch(
        f"{STUDIO}/sessions/{found['id']}",
        json={"starts_at": "2026-12-10T18:00:00"},
        headers=headers,
    )
    assert response.json()["rescheduled_from"] is None


async def test_part_of_a_group_cancels_and_gets_a_refund(client, headers):
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    booking = (
        await post(
            client,
            headers,
            f"/sessions/{found['id']}/bookings",
            name="Milena",
            adults=7,
            payment={"date": "2026-11-10"},
        )
    )["booking"]
    assert booking["total"] == 28000

    # More than was paid cannot go back
    await post(
        client,
        headers,
        f"/bookings/{booking['id']}/cancel",
        expect=422,
        adults=1,
        refund={"amount": 30000},
    )

    result = await post(
        client,
        headers,
        f"/bookings/{booking['id']}/cancel",
        expect=200,
        adults=1,
        refund={"amount": 4000, "date": "2026-11-18"},
    )
    after = result["booking"]
    assert after["status"] == "booked"
    assert after["adults"] == 6
    assert after["cancelled_adults"] == 1
    assert after["total"] == 24000
    assert after["payment"]["paid"] == 24000
    assert after["payment"]["refunded"] == 4000
    assert after["payment"]["status"] == "paid"
    assert result["entry"]["kind"] == "refund"

    november = await summary(client, headers, "2026-11")
    assert totals(november)["income"] == 24000  # net of the refund
    assert totals(november)["refunds"] == 4000
    assert account_row(november, "Cash jar")["closing"] == 24000
    workshop = next(c for c in november["categories"] if c["name"] == "Workshop")
    assert workshop["amount"] == 24000

    # Seats that are not there cannot be cancelled; nothing named cancels all
    await post(client, headers, f"/bookings/{booking['id']}/cancel", expect=422, adults=9)
    whole = await post(client, headers, f"/bookings/{booking['id']}/cancel", expect=200)
    assert whole["booking"]["status"] == "cancelled"
    # Money hangs off it: it is cancelled, not deleted
    response = await client.delete(f"{STUDIO}/bookings/{booking['id']}", headers=headers)
    assert response.status_code == 409
    # Unmarking paid would hide a refund
    response = await client.delete(f"{STUDIO}/bookings/{booking['id']}/pay", headers=headers)
    assert response.status_code == 409


async def test_a_named_attendee_who_cannot_come(client, headers):
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    booking = (
        await post(
            client,
            headers,
            f"/sessions/{found['id']}/bookings",
            name="Milena",
            adults=3,
            attendees=[{"name": "Kaća"}, {"name": "Dunja"}],
        )
    )["booking"]
    kaca = next(a for a in booking["attendees"] if a["name"] == "Kaća")
    after = (
        await post(
            client,
            headers,
            f"/bookings/{booking['id']}/cancel",
            expect=200,
            attendee_ids=[kaca["id"]],
        )
    )["booking"]
    assert after["adults"] == 2
    assert after["total"] == 8000
    assert next(a for a in after["attendees"] if a["name"] == "Kaća")["status"] == "cancelled"

    # One of the group did not show; the rest came
    dunja = next(a for a in after["attendees"] if a["name"] == "Dunja")
    response = await client.patch(
        f"{STUDIO}/attendees/{dunja['id']}", json={"status": "no_show"}, headers=headers
    )
    assert response.status_code == 200
    result = await post(client, headers, f"/sessions/{found['id']}/attended", expect=200)
    assert result["session"]["attended"] == 1  # Milena
    assert result["session"]["no_show"] == 1  # Dunja


# --- Course blocks ------------------------------------------------------------------------


async def test_a_course_block_counts_classes_used_and_left_with_a_make_up(client, headers):
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    assert course["classes_per_block"] == 4
    series = await post(
        client,
        headers,
        "/sessions/series",
        program_id=course["id"],
        starts_at="2026-11-03T18:00:00",
        count=6,
    )
    first, second, *_, sixth = series

    result = await post(
        client,
        headers,
        "/enrollments",
        name="Ljiljana",
        members=[{"name": "Tara"}, {"name": "Lena"}],
        program_id=course["id"],
        total=16000,  # a family price: 2 × 9 000 − 2 000
        first_session_id=first["id"],
        payment={},
    )
    block = result["enrollment"]
    assert block["total"] == 16000
    assert block["discount_amount"] == 2000
    assert block["payment"]["status"] == "paid"
    assert len(block["classes"]) == 8
    tara = next(m for m in block["members"] if m["name"] == "Tara")
    assert (tara["used"], tara["booked"], tara["left"], tara["to_schedule"]) == (0, 4, 4, 0)
    categories = await names_of(client, headers, "/money/categories")
    assert categories[result["entry"]["category_id"]] == "Course"

    # The classes are on the roster, paid by the block (they carry its state)
    roster = await get(client, headers, f"/studio/sessions/{first['id']}")
    assert {b["payment"]["status"] for b in roster["bookings"]} == {"paid"}
    assert {b["payment"]["total"] for b in roster["bookings"]} == {16000}
    class_id = roster["bookings"][0]["id"]
    response = await client.post(f"{STUDIO}/bookings/{class_id}/pay", json={}, headers=headers)
    assert response.status_code == 422

    # First class: both came
    await post(client, headers, f"/sessions/{first['id']}/attended", expect=200)
    # Tara cancels the second in time: the class is not used and can be made up
    tara_id = tara["client_id"]
    second_roster = await get(client, headers, f"/studio/sessions/{second['id']}")
    taras = next(b for b in second_roster["bookings"] if b["client_id"] == tara_id)
    await post(client, headers, f"/bookings/{taras['id']}/cancel", expect=200)

    block = (await get(client, headers, f"/studio/enrollments/{block['id']}"))["enrollment"]
    tara = next(m for m in block["members"] if m["client_id"] == tara_id)
    assert (tara["used"], tara["booked"], tara["cancelled"]) == (1, 2, 1)
    assert (tara["left"], tara["to_schedule"]) == (3, 1)

    made_up = await post(
        client,
        headers,
        f"/enrollments/{block['id']}/classes",
        client_id=tara_id,
        session_id=sixth["id"],
    )
    tara = next(m for m in made_up["enrollment"]["members"] if m["client_id"] == tara_id)
    assert tara["to_schedule"] == 0
    assert any(c["is_makeup"] for c in made_up["enrollment"]["classes"])
    # No class left to schedule
    await post(
        client,
        headers,
        f"/enrollments/{block['id']}/classes",
        expect=422,
        client_id=tara_id,
        session_id=series[4]["id"],
    )

    # Paid and used: not deleted
    response = await client.delete(f"{STUDIO}/enrollments/{block['id']}", headers=headers)
    assert response.status_code == 409
    # A block is for a course
    workshop = await program(client, headers)
    await post(client, headers, "/enrollments", expect=422, name="Ana", program_id=workshop["id"])


# --- Events -------------------------------------------------------------------------------


async def test_an_event_with_an_advance_its_costs_and_its_result(client, headers):
    team = await get(client, headers, "/team")
    assert [m["name"] for m in team] == ["Milica", "Tijana", "Stefan"]
    milica = team[0]["id"]
    building = await program(
        client,
        headers,
        name="Team building",
        kind="event",
        event_type="team_building",
        price=None,
        capacity=None,
    )
    result = await post(
        client,
        headers,
        "/events",
        program_id=building["id"],
        starts_at="2026-12-18T17:00:00",
        name="Firma d.o.o.",
        kind="company",
        adults=15,
        total=60000,
        team_ids=[milica],
        advance={"amount": 20000, "date": "2026-11-20"},
    )
    event = result["event"]
    assert event["event_type"] == "team_building"
    assert event["agreed"] == 60000
    assert event["payment"]["status"] == "partly_paid"
    assert event["payment"]["due"] == 40000
    assert [m["name"] for m in event["session"]["team"]] == ["Milica"]
    advance = await get(client, headers, f"/money/entries/{result['entry']['id']}")
    assert advance["needs_invoice"] is True  # a company pays
    categories = await names_of(client, headers, "/money/categories")
    assert categories[advance["category_id"]] == "Team building"

    # Clay bought from the advance, before the event
    accounts, by_name = await book(client, headers)
    await entry(
        client,
        headers,
        kind="expense",
        amount=8000,
        account_id=accounts["Cash jar"]["id"],
        category_id=by_name["Clay & glazes"]["id"],
        date="2026-11-25",
        session_id=event["session"]["id"],
    )
    event = await get(client, headers, f"/studio/events/{event['session']['id']}")
    assert [c["amount"] for c in event["costs"]] == [8000]
    assert event["money"] == [{"currency": "RSD", "income": 20000, "costs": 8000, "result": 12000}]

    # The rest after it
    rest = await post(client, headers, "/payments", booking_id=event["booking"]["id"])
    assert rest["entry"]["amount"] == 40000
    event = await get(client, headers, f"/studio/events/{event['session']['id']}")
    assert event["payment"]["status"] == "paid"
    assert len(event["advances"]) == 2
    assert event["money"][0]["result"] == 52000

    listed = await get(client, headers, "/studio/events", **{"from": "2026-12-01"})
    assert [e["session"]["id"] for e in listed] == [event["session"]["id"]]

    # Who ran it is in use
    admin_free = await client.delete(f"{PREFIX}/team/{milica}", headers=headers)
    assert admin_free.status_code == 403


# --- Vouchers -------------------------------------------------------------------------------


async def test_a_voucher_is_income_when_sold_and_no_new_money_when_used(client, headers):
    wheel = await program(client, headers, price=4000)
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")

    sold = await post(
        client,
        headers,
        "/vouchers",
        buyer={"name": "Marko", "channel": "instagram"},
        recipient_name="Ana",
        value=4000,
        sold_on="2026-11-05",
        payment={},
    )
    voucher = sold["voucher"]
    assert voucher["code"] == "V-2026-001"
    assert voucher["status"] == "sold"
    assert voucher["program_kind"] == "workshop"
    assert voucher["channel"] == "instagram"
    assert voucher["payment"]["status"] == "paid"
    assert sold["entry"]["date"] == "2026-11-05"
    categories = await names_of(client, headers, "/money/categories")
    assert categories[sold["entry"]["category_id"]] == "Voucher"
    assert totals(await summary(client, headers, "2026-11"))["income"] == 4000

    booked = await post(
        client,
        headers,
        f"/sessions/{found['id']}/bookings",
        name="Ana",
        voucher_ids=[voucher["id"]],
    )
    payment = booked["booking"]["payment"]
    assert (payment["paid"], payment["vouchers"], payment["due"]) == (0, 4000, 0)
    assert payment["status"] == "paid"
    assert [v["code"] for v in booked["booking"]["vouchers"]] == ["V-2026-001"]
    assert totals(await summary(client, headers, "2026-12"))["income"] == 0

    used = await get(client, headers, f"/studio/vouchers/{voucher['id']}")
    assert used["status"] == "redeemed"
    assert used["redeemed_for"].startswith("Wheel throwing")
    assert used["recipient_name"] == "Ana"  # the profile it was used by

    # Once only; taken off, it is back to sold
    other = await new_session(client, headers, wheel["id"], "2026-12-17T18:00:00")
    second = (await post(client, headers, f"/sessions/{other['id']}/bookings", name="Iva"))[
        "booking"
    ]
    await post(
        client,
        headers,
        f"/vouchers/{voucher['id']}/redeem",
        expect=409,
        booking_id=second["id"],
    )
    response = await client.delete(f"{STUDIO}/vouchers/{voucher['id']}/redeem", headers=headers)
    assert response.json()["voucher"]["status"] == "sold"

    # A course voucher on a workshop is allowed, and said
    course_voucher = (
        await post(
            client,
            headers,
            "/vouchers",
            buyer={"client_id": booked["booking"]["client_id"]},
            program_id=course["id"],
        )
    )["voucher"]
    assert course_voucher["value"] == 9000
    assert course_voucher["code"] == "V-2026-002"
    assert course_voucher["payment"]["status"] == "unpaid"
    # Not paid for yet: it covers nothing
    refused = await post(
        client,
        headers,
        f"/vouchers/{course_voucher['id']}/redeem",
        expect=422,
        booking_id=second["id"],
    )
    assert refused["detail"] == (
        "Voucher V-2026-002 is not paid yet (0 RSD of 9 000 RSD) — record its payment first"
    )
    await post(client, headers, "/payments", voucher_id=course_voucher["id"])
    redeemed = await post(
        client,
        headers,
        f"/vouchers/{course_voucher['id']}/redeem",
        expect=200,
        booking_id=second["id"],
    )
    assert redeemed["warning"] == "Voucher V-2026-002 was for Ceramics course"

    # The buyer's profile lists it
    marko = (await get(client, headers, "/studio/clients", q="Marko"))[0]
    assert marko["stats"]["vouchers_bought"] == 1
    assert marko["channel"] == "instagram"


# --- Sales ----------------------------------------------------------------------------------


async def test_a_product_sold_at_another_sales_point_and_a_kiln_firing(client, headers):
    points = await get(client, headers, "/studio/sales-points")
    assert [(p["name"], p["kind"]) for p in points] == [("Studio", "studio")]
    store = await post(client, headers, "/sales-points", name="Concept store Dorćol")
    assert store["kind"] == "shop"
    mug = await post(client, headers, "/products", name="Mug", price=2500)

    sold = await post(
        client,
        headers,
        "/sales",
        product_id=mug["id"],
        quantity=2,
        sales_point_id=store["id"],
        date="2026-11-14",
        payment={"date": "2026-11-30"},
    )
    sale = sold["sale"]
    assert (sale["description"], sale["unit_price"], sale["total"]) == ("Mug", 2500, 5000)
    assert sale["sales_point_name"] == "Concept store Dorćol"
    assert sale["payment"]["status"] == "paid"
    categories = await names_of(client, headers, "/money/categories")
    assert categories[sold["entry"]["category_id"]] == "Product sale"
    assert sold["entry"]["date"] == "2026-11-30"

    plate = (await post(client, headers, "/sales", description="Plate", unit_price=3000))["sale"]
    assert plate["sales_point_name"] == "Studio"
    assert plate["payment"]["status"] == "unpaid"

    at_store = await get(client, headers, "/studio/sales", sales_point_id=store["id"])
    assert [s["id"] for s in at_store] == [sale["id"]]

    # A kiln firing is a service
    firing = await program(client, headers, name="Kiln firing", kind="service", price=1500)
    service = await post(
        client, headers, "/sales", kind="service", program_id=firing["id"], payment={}
    )
    assert categories[service["entry"]["category_id"]] == "Services (kiln firing…)"
    await post(
        client,
        headers,
        "/sales",
        expect=422,
        kind="service",
        program_id=firing["id"],
        sales_point_id=store["id"],
    )
    await post(client, headers, "/sales", expect=422, description="Bowl")  # no price
    # Refund part of a sale
    refund = await post(client, headers, "/refunds", sale_id=sale["id"], amount=2500)
    assert refund["payment"]["paid"] == 2500
    assert refund["payment"]["status"] == "partly_paid"
    # The store has a sale: archived, not deleted
    response = await client.delete(f"{STUDIO}/sales-points/{store['id']}", headers=headers)
    assert response.status_code == 409


# --- Money: groups, books, payouts, counts, balance ------------------------------------------


async def test_expense_groups_and_payouts_to_the_team(client, headers):
    accounts, categories = await book(client, headers)
    jar = accounts["Cash jar"]["id"]
    tijana = next(m for m in await get(client, headers, "/team") if m["name"] == "Tijana")
    assert categories["Rent"]["group"] == "fixed"
    assert categories["Ads"]["group"] == "marketing"
    assert categories["Workshop"]["group"] is None

    for name, amount in (("Rent", 30000), ("Ads", 5000), ("Clay & glazes", 7000)):
        await entry(
            client,
            headers,
            kind="expense",
            amount=amount,
            account_id=jar,
            category_id=categories[name]["id"],
            date="2026-11-03",
        )
    await entry(
        client,
        headers,
        kind="expense",
        amount=10000,
        account_id=jar,
        category_id=categories["Team payouts (Tijana, Stefan)"]["id"],
        team_member_id=tijana["id"],
        date="2026-11-30",
    )
    # A payout goes to someone on the team, and only an expense names them
    await entry(
        client,
        headers,
        expect=422,
        kind="income",
        amount=10,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        team_member_id=tijana["id"],
        date="2026-11-30",
    )

    november = await summary(client, headers, "2026-11")
    groups = {g["group"]: g["amount"] for g in november["groups"]}
    assert groups == {"fixed": 30000, "marketing": 5000, "materials": 7000, "payouts": 10000}
    assert november["marketing"] == [{"currency": "RSD", "amount": 5000}]
    assert [(p["name"], p["amount"]) for p in november["payouts"]] == [("Tijana", 10000)]

    team = await get(client, headers, "/team", month="2026-11")
    assert next(m for m in team if m["name"] == "Tijana")["payouts"] == [
        {"currency": "RSD", "amount": 10000}
    ]

    # An income category has no group
    response = await client.post(
        f"{MONEY}/categories",
        json={"name": "Gifts", "direction": "income", "group": "other"},
        headers=headers,
    )
    assert response.status_code == 422


async def test_the_shops_money_is_its_own_book_in_the_same_jar(client, headers):
    accounts, categories = await book(client, headers)
    jar = accounts["Cash jar"]["id"]
    await entry(
        client,
        headers,
        kind="income",
        amount=8000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-11-03",
    )
    await entry(
        client,
        headers,
        kind="income",
        amount=10000,
        account_id=jar,
        category_id=categories["Product sale"]["id"],
        book="radnja",
        date="2026-11-04",
    )

    studio = await summary(client, headers, "2026-11")
    assert studio["book"] == "studio"
    assert totals(studio)["income"] == 8000
    assert totals(studio)["other_books"] == 10000
    jar_row = account_row(studio, "Cash jar")
    assert (jar_row["income"], jar_row["other_books"], jar_row["closing"]) == (8000, 10000, 18000)

    response = await client.get(
        f"{MONEY}/summary", params={"month": "2026-11", "book": "radnja"}, headers=headers
    )
    assert totals(response.json())["income"] == 10000
    assert totals(response.json())["closing"] == 18000  # the jar holds both

    listed = await get(client, headers, "/money/entries", month="2026-11")
    assert [e["amount"] for e in listed] == [8000]
    listed = await get(client, headers, "/money/entries", month="2026-11", book="all")
    assert len(listed) == 2


async def test_counting_the_jar_writes_the_difference_and_the_balance_shows_it(client, headers):
    accounts, categories = await book(client, headers)
    jar = accounts["Cash jar"]["id"]
    await entry(
        client,
        headers,
        kind="income",
        amount=10000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-11-03",
    )
    wallet = await client.post(
        f"{MONEY}/accounts",
        json={"name": "Milica's wallet", "kind": "wallet", "opening_date": "2026-11-01"},
        headers=headers,
    )
    assert wallet.status_code == 201, wallet.text
    await entry(
        client,
        headers,
        kind="transfer",
        amount=2000,
        account_id=jar,
        to_account_id=wallet.json()["id"],
        date="2026-11-05",
    )

    response = await client.post(
        f"{MONEY}/counts",
        json={"account_id": jar, "counted": 7500, "date": "2026-11-10", "note": "Jar"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    count = response.json()
    assert (count["expected"], count["counted"], count["difference"]) == (8000, 7500, -500)
    line = count["entry"]
    assert (line["kind"], line["amount"], line["count_id"]) == ("expense", 500, count["id"])

    # The difference line keeps its amount and account
    response = await client.patch(
        f"{MONEY}/entries/{line['id']}", json={"amount": 100}, headers=headers
    )
    assert response.status_code == 422
    response = await client.patch(
        f"{MONEY}/entries/{line['id']}", json={"note": "Change given wrong"}, headers=headers
    )
    assert response.status_code == 200

    november = await summary(client, headers, "2026-11")
    assert totals(november)["adjustments"] == -500
    assert account_row(november, "Cash jar")["closing"] == 7500

    balance = await get(client, headers, "/money/balance", date="2026-11-30")
    jar_row = next(a for a in balance["accounts"] if a["account_id"] == jar)
    assert jar_row["balance"] == 7500
    assert jar_row["last_count"]["difference"] == -500
    rsd = next(t for t in balance["totals"] if t["currency"] == "RSD")
    assert (rsd["cash"], rsd["bank"], rsd["total"]) == (9500, 0, 9500)

    # Deleting the count deletes its line
    response = await client.delete(f"{MONEY}/counts/{count['id']}", headers=headers)
    assert response.status_code == 200
    assert (await client.get(f"{MONEY}/entries/{line['id']}", headers=headers)).status_code == 404


# --- Clients ---------------------------------------------------------------------------------


async def test_a_company_client_with_its_history_payments_and_vouchers(client, headers):
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-11-20T18:00:00")
    firm = await post(
        client, headers, "/clients", name="Firma d.o.o.", kind="company", tax_id="123456789"
    )
    assert firm["kind"] == "company"
    await post(
        client,
        headers,
        f"/sessions/{found['id']}/bookings",
        client_id=firm["id"],
        payer_attends=False,
        adults=0,
        children=0,
        attendees=[],
        expect=422,  # no seat at all
    )
    booked = await post(
        client,
        headers,
        f"/sessions/{found['id']}/bookings",
        client_id=firm["id"],
        payer_attends=False,
        adults=5,
        payment={},
    )
    assert booked["booking"]["client_kind"] == "company"

    detail = await get(client, headers, f"/studio/clients/{firm['id']}")
    assert detail["stats"]["bookings"] == 1
    assert detail["stats"]["paid"] == [{"currency": "RSD", "amount": 20000}]
    assert [p["amount"] for p in detail["payments"]] == [20000]
    assert [v["role"] for v in detail["history"]] == ["payer"]

    companies = await get(client, headers, "/studio/clients", kind="company")
    assert [c["name"] for c in companies] == ["Firma d.o.o."]

    admin = await signed_in(client, None, None, email="other@example.com")
    response = await client.delete(f"{STUDIO}/clients/{firm['id']}", headers=admin)
    assert response.status_code == 403
