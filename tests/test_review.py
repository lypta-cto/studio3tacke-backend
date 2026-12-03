"""
The findings of the business-logic review, one test (or a few) each: jar
counts that correct history without reading as profit, counts entered in any
order, classes of an unpaid block, cancelling a session, vouchers that must
be paid and can be refunded, card charges in EUR on the RSD bank account,
sessions whose date is to be set, a total above the seat price, payouts
beside the net, locked count lines, money bounds, an event's seats, missing
categories, the entry filters, and the nits.
"""

import pytest
from httpx import AsyncClient

from app.core import clock
from app.core.config import settings
from tests.test_money import account_row, book, entry, signed_in, summary, totals
from tests.test_studio import new_session, program

PREFIX = settings.API_V1_PREFIX
STUDIO = f"{PREFIX}/studio"
MONEY = f"{PREFIX}/money"


@pytest.fixture
async def headers(client: AsyncClient) -> dict:
    return await signed_in(client)


async def call(
    client: AsyncClient, headers: dict, method: str, path: str, expect: int = 200, **body
) -> dict:
    response = await client.request(method, f"{PREFIX}{path}", json=body, headers=headers)
    assert response.status_code == expect, response.text
    return response.json()


async def post(client, headers, path, expect=201, **body):
    return await call(client, headers, "POST", path, expect, **body)


async def patch(client, headers, path, expect=200, **body):
    return await call(client, headers, "PATCH", path, expect, **body)


async def get(client: AsyncClient, headers: dict, path: str, **params):
    response = await client.get(f"{PREFIX}{path}", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def count(client, headers, account_id, counted, day, expect=201, **extra) -> dict:
    return await post(
        client,
        headers,
        "/money/counts",
        expect,
        account_id=account_id,
        counted=counted,
        date=day,
        **extra,
    )


async def counts_by_day(client, headers, account_id) -> dict:
    return {
        c["date"]: (c["expected"], c["counted"], c["difference"])
        for c in await get(client, headers, "/money/counts", account_id=account_id)
    }


# --- 1. Count differences are not income or expense ------------------------------------


async def test_a_count_difference_moves_the_balance_but_is_not_profit(client, headers):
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
    # Her history starts at zero: the first count finds 60 000 more
    first = await count(client, headers, jar, 68000, "2026-11-10")
    assert (first["expected"], first["difference"]) == (8000, 60000)
    assert first["entry"]["kind"] == "income"

    november = await summary(client, headers, "2026-11")
    rsd = totals(november)
    assert (rsd["income"], rsd["expense"], rsd["net"]) == (8000, 0, 8000)
    assert rsd["adjustments"] == 60000
    assert rsd["closing"] == 68000
    jar_row = account_row(november, "Cash jar")
    assert (jar_row["income"], jar_row["adjustments"], jar_row["closing"]) == (8000, 60000, 68000)
    assert [c["name"] for c in november["categories"]] == ["Workshop"]

    year = await get(client, headers, "/money/summary/year", year=2026)
    [nov] = year["months"][10]["totals"]
    assert (nov["income"], nov["net"], nov["adjustments"]) == (8000, 8000, 60000)

    balance = await get(client, headers, "/money/balance", date="2026-11-30")
    assert next(a for a in balance["accounts"] if a["account_id"] == jar)["balance"] == 68000

    # Tappable: the count lines on their own, and the lines income adds up
    only = await get(client, headers, "/money/entries", month="2026-11", adjustments_only="true")
    assert [e["amount"] for e in only] == [60000]
    without = await get(
        client, headers, "/money/entries", month="2026-11", adjustments_only="false"
    )
    assert [e["amount"] for e in without] == [8000]


# --- 2. Counts in any order ------------------------------------------------------------


async def _jar_with_a_payment(client, headers) -> tuple[str, dict]:
    accounts, categories = await book(client, headers)
    jar = accounts["Cash jar"]["id"]
    await entry(
        client,
        headers,
        kind="income",
        amount=8000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-11-01",
    )
    return jar, categories


@pytest.mark.parametrize("order", ["in_order", "later_count_first"])
async def test_counts_are_right_whatever_order_they_were_entered_in(client, headers, order):
    jar, _ = await _jar_with_a_payment(client, headers)
    days = [("2026-11-05", 7000), ("2026-11-10", 10000)]
    if order == "later_count_first":
        days.reverse()
    for day, counted in days:
        await count(client, headers, jar, counted, day)

    # 5 Nov: the book said 8 000, 7 000 was there; 10 Nov: from 7 000, 3 000 more
    assert await counts_by_day(client, headers, jar) == {
        "2026-11-05": (8000, 7000, -1000),
        "2026-11-10": (7000, 10000, 3000),
    }
    balance = await get(client, headers, "/money/balance", date="2026-11-10")
    assert next(a for a in balance["accounts"] if a["account_id"] == jar)["balance"] == 10000
    november = await summary(client, headers, "2026-11")
    assert totals(november)["adjustments"] == 2000
    assert totals(november)["closing"] == 10000


async def test_a_line_typed_later_for_an_earlier_day_moves_the_counts_after_it(client, headers):
    jar, categories = await _jar_with_a_payment(client, headers)
    await count(client, headers, jar, 7000, "2026-11-05")
    await count(client, headers, jar, 10000, "2026-11-10")

    # A workshop on 3 Nov she forgot: the first count was 1 500 short, not 1 000
    late = await entry(
        client,
        headers,
        kind="income",
        amount=500,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-11-03",
    )
    # …and 1 000 on 7 Nov: the second count finds only 2 000 more
    await entry(
        client,
        headers,
        kind="income",
        amount=1000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-11-07",
    )
    assert await counts_by_day(client, headers, jar) == {
        "2026-11-05": (8500, 7000, -1500),
        "2026-11-10": (8000, 10000, 2000),
    }
    lines = await get(client, headers, "/money/entries", month="2026-11", adjustments_only="true")
    assert sorted((e["kind"], e["amount"]) for e in lines) == [
        ("expense", 1500),
        ("income", 2000),
    ]

    # Deleting the late line puts it back; so does deleting the first count
    response = await client.delete(f"{MONEY}/entries/{late['id']}", headers=headers)
    assert response.status_code == 200
    assert (await counts_by_day(client, headers, jar))["2026-11-05"] == (8000, 7000, -1000)
    first = next(
        c
        for c in await get(client, headers, "/money/counts", account_id=jar)
        if c["date"] == "2026-11-05"
    )
    response = await client.delete(f"{MONEY}/counts/{first['id']}", headers=headers)
    assert response.status_code == 200
    assert await counts_by_day(client, headers, jar) == {"2026-11-10": (9000, 10000, 1000)}

    # A count that matches leaves no line
    await count(client, headers, jar, 10000, "2026-11-20")
    assert (await counts_by_day(client, headers, jar))["2026-11-20"] == (10000, 10000, 0)


# --- 11. A count's line is the count's ---------------------------------------------------


async def test_a_count_line_only_takes_an_explanation(client, headers):
    jar, categories = await _jar_with_a_payment(client, headers)
    line = (await count(client, headers, jar, 7500, "2026-11-10"))["entry"]
    for change in (
        {"amount": 100},
        {"date": "2026-11-11"},
        {"kind": "income"},
        {"book": "radnja"},
        {"currency": "EUR"},
        {"account_id": (await book(client, headers))[0]["Bank account"]["id"]},
    ):
        response = await client.patch(f"{MONEY}/entries/{line['id']}", json=change, headers=headers)
        assert response.status_code == 422, change
    # The same values sent back (a whole form) are fine, and so is a note
    explained = await patch(
        client,
        headers,
        f"/money/entries/{line['id']}",
        amount=line["amount"],
        date=line["date"],
        note="Change given wrong",
        category_id=categories["Other expense"]["id"],
    )
    assert explained["note"] == "Change given wrong"

    response = await client.delete(f"{MONEY}/entries/{line['id']}", headers=headers)
    assert response.status_code == 422
    assert "delete the count" in response.json()["detail"]


# --- 7. A card charge in EUR on the RSD bank account --------------------------------------


async def test_a_bank_line_is_in_the_banks_currency_with_the_original_beside_it(client, headers):
    accounts, categories = await book(client, headers)
    bank, jar = accounts["Bank account"]["id"], accounts["Cash jar"]["id"]
    ads = categories["Ads"]["id"]

    refused = await entry(
        client,
        headers,
        422,
        kind="expense",
        amount=40,
        currency="EUR",
        account_id=bank,
        category_id=ads,
        date="2026-11-04",
    )
    assert refused["detail"] == (
        "Bank account holds RSD — enter the RSD that left it as the amount, "
        "and the 40 EUR as the original amount"
    )
    charge = await entry(
        client,
        headers,
        kind="expense",
        amount=4700,
        original_amount=40,
        original_currency="eur",
        account_id=bank,
        category_id=ads,
        date="2026-11-04",
    )
    assert (charge["amount"], charge["currency"]) == (4700, "RSD")
    assert (charge["original_amount"], charge["original_currency"]) == (40, "EUR")
    # Half an original is refused
    await entry(
        client,
        headers,
        422,
        kind="expense",
        amount=4700,
        original_amount=40,
        account_id=bank,
        category_id=ads,
    )
    # The jar can hold a 50 EUR note
    await entry(
        client,
        headers,
        kind="income",
        amount=50,
        currency="EUR",
        account_id=jar,
        category_id=categories["Other income"]["id"],
        date="2026-11-05",
    )

    november = await summary(client, headers, "2026-11")
    assert {(a["name"], a["currency"]) for a in november["accounts"]} == {
        ("Cash jar", "RSD"),
        ("Cash jar", "EUR"),
        ("Bank account", "RSD"),
    }
    assert account_row(november, "Bank account")["closing"] == -4700
    assert totals(november)["expense"] == 4700  # the RSD, never the 40 EUR


# --- 10. What the team took is not a loss -------------------------------------------------


async def test_the_month_and_the_year_show_the_net_before_payouts(client, headers):
    accounts, categories = await book(client, headers)
    jar = accounts["Cash jar"]["id"]
    await entry(
        client,
        headers,
        kind="income",
        amount=100000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-11-03",
    )
    await entry(
        client,
        headers,
        kind="expense",
        amount=20000,
        account_id=jar,
        category_id=categories["Rent"]["id"],
        date="2026-11-04",
    )
    for _ in range(3):  # "we took 30 000 each"
        await entry(
            client,
            headers,
            kind="expense",
            amount=30000,
            account_id=jar,
            category_id=categories["Profit split"]["id"],
            date="2026-11-30",
        )
    rsd = totals(await summary(client, headers, "2026-11"))
    assert (rsd["net"], rsd["payouts"], rsd["net_before_payouts"]) == (-10000, 90000, 80000)
    year = await get(client, headers, "/money/summary/year", year=2026)
    [whole] = year["totals"]
    assert (whole["net"], whole["payouts"], whole["net_before_payouts"]) == (-10000, 90000, 80000)
    # And the payout lines are a tap away
    paid_out = await get(client, headers, "/money/entries", month="2026-11", group="payouts")
    assert [e["amount"] for e in paid_out] == [30000, 30000, 30000]


# --- 3. Marked paid owes nothing; 17. no price is not paid --------------------------------


async def test_marked_paid_owes_nothing_and_no_price_is_not_paid(client, headers):
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")
    lara = (await post(client, headers, f"/studio/sessions/{found['id']}/bookings", name="Lara"))[
        "booking"
    ]
    marked = await post(client, headers, f"/studio/bookings/{lara['id']}/pay", 200, record=False)
    assert marked["booking"]["payment"]["due"] == 0
    assert marked["booking"]["payment"]["status"] == "paid"

    party = await program(client, headers, name="Birthday", kind="event", price=None)
    event = await post(
        client,
        headers,
        "/studio/events",
        program_id=party["id"],
        starts_at="2026-12-12T11:00:00",
        name="Lena's mum",
        advance={"amount": 5000},
    )
    payment = event["event"]["payment"]
    assert (payment["status"], payment["paid"], payment["due"]) == ("no_price", 5000, None)
    assert event["event"]["booking"]["paid"] is False


# --- 4. A class of an unpaid block is unpaid ----------------------------------------------


async def test_a_class_carries_its_blocks_payment(client, headers):
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    series = await post(
        client,
        headers,
        "/studio/sessions/series",
        program_id=course["id"],
        starts_at="2026-11-03T18:00:00",
        count=4,
    )
    block = (
        await post(
            client,
            headers,
            "/studio/enrollments",
            name="Ljiljana",
            program_id=course["id"],
            first_session_id=series[0]["id"],
        )
    )["enrollment"]
    roster = await get(client, headers, f"/studio/sessions/{series[0]['id']}")
    [lesson] = roster["bookings"]
    assert (lesson["payment"]["status"], lesson["paid"]) == ("unpaid", False)
    assert lesson["payment"]["total"] == 9000

    await post(client, headers, f"/studio/sessions/{series[0]['id']}/attended", 200)
    overview = await get(client, headers, "/studio/overview", **{"from": "2026-11-03"})
    assert overview["sessions"][0]["unpaid"] == 1
    assert overview["unpaid"] == 1

    await post(client, headers, "/studio/payments", enrollment_id=block["id"], amount=4000)
    roster = await get(client, headers, f"/studio/sessions/{series[0]['id']}")
    assert roster["bookings"][0]["payment"]["status"] == "partly_paid"
    await post(client, headers, "/studio/payments", enrollment_id=block["id"])
    roster = await get(client, headers, f"/studio/sessions/{series[0]['id']}")
    assert roster["bookings"][0]["paid"] is True
    assert roster["unpaid"] == 0


# --- 5. Cancelling a session cancels its bookings -----------------------------------------


async def test_cancelling_a_session_frees_its_classes_and_names_the_money(client, headers):
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    series = await post(
        client,
        headers,
        "/studio/sessions/series",
        program_id=course["id"],
        starts_at="2026-11-03T18:00:00",
        count=5,
    )
    block = (
        await post(
            client,
            headers,
            "/studio/enrollments",
            name="Tara",
            program_id=course["id"],
            first_session_id=series[0]["id"],
            payment={},
        )
    )["enrollment"]
    assert block["members"][0]["to_schedule"] == 0

    cancelled = await patch(
        client, headers, f"/studio/sessions/{series[1]['id']}", status="cancelled"
    )
    assert cancelled["status"] == "cancelled"
    assert {b["status"] for b in cancelled["bookings"]} == {"cancelled"}
    assert cancelled["warning"] is None  # a class's money is the block's
    block = await get(client, headers, f"/studio/enrollments/{block['id']}")
    assert block["enrollment"]["members"][0]["to_schedule"] == 1  # a make-up is free

    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")
    await post(client, headers, f"/studio/sessions/{found['id']}/bookings", name="Ana", payment={})
    await post(client, headers, f"/studio/sessions/{found['id']}/bookings", name="Iva")
    cancelled = await patch(client, headers, f"/studio/sessions/{found['id']}", status="cancelled")
    assert {b["status"] for b in cancelled["bookings"]} == {"cancelled"}
    assert cancelled["warning"] == (
        "Money was paid on 1 booking of this session — refund it from each if it goes back: "
        "Ana (4 000 RSD)"
    )
    # Nothing went back by itself
    ana = next(b for b in cancelled["bookings"] if b["client_name"] == "Ana")
    assert ana["payment"]["paid"] == 4000


# --- 6. Vouchers --------------------------------------------------------------------------


async def test_a_refunded_voucher_is_void_and_a_cancelled_booking_frees_its_voucher(
    client, headers
):
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")

    sold = (
        await post(
            client, headers, "/studio/vouchers", buyer={"name": "Marko"}, value=4000, payment={}
        )
    )["voucher"]
    booked = (
        await post(
            client,
            headers,
            f"/studio/sessions/{found['id']}/bookings",
            name="Ana",
            voucher_ids=[sold["id"]],
        )
    )["booking"]
    # (c) Ana cancels: the voucher is free again
    cancelled = await post(client, headers, f"/studio/bookings/{booked['id']}/cancel", 200)
    assert cancelled["booking"]["vouchers"] == []
    voucher = await get(client, headers, f"/studio/vouchers/{sold['id']}")
    assert (voucher["status"], voucher["redeemed_booking_id"]) == ("sold", None)

    # (a) Marko gets his money back: the voucher is void
    refund = await post(client, headers, "/studio/refunds", voucher_id=sold["id"], amount=4000)
    assert refund["payment"]["paid"] == 0
    voucher = await get(client, headers, f"/studio/vouchers/{sold['id']}")
    assert voucher["status"] == "refunded"
    other = (await post(client, headers, f"/studio/sessions/{found['id']}/bookings", name="Iva"))[
        "booking"
    ]
    refused = await post(
        client, headers, f"/studio/vouchers/{sold['id']}/redeem", 422, booking_id=other["id"]
    )
    assert refused["detail"] == "Voucher V-2026-001 was refunded — it cannot be used"

    # (b) A voucher not paid for covers nothing
    unpaid = (await post(client, headers, "/studio/vouchers", buyer={"name": "Lara"}, value=4000))[
        "voucher"
    ]
    refused = await post(
        client, headers, f"/studio/vouchers/{unpaid['id']}/redeem", 422, booking_id=other["id"]
    )
    assert "not paid yet" in refused["detail"]

    # A used voucher is taken off before its money goes back
    await post(client, headers, "/studio/payments", voucher_id=unpaid["id"])
    await post(
        client, headers, f"/studio/vouchers/{unpaid['id']}/redeem", 200, booking_id=other["id"]
    )
    refused = await post(
        client, headers, "/studio/refunds", 422, voucher_id=unpaid["id"], amount=4000
    )
    assert "take it off first" in refused["detail"]


# --- 8. Date to be set --------------------------------------------------------------------


async def test_a_session_can_wait_for_its_date(client, headers):
    party = await program(client, headers, name="Birthday", kind="event", price=2500)
    event = await post(
        client,
        headers,
        "/studio/events",
        program_id=party["id"],
        name="Lena's mum",
        children=10,
        payer_attends=False,
        advance={"amount": 5000},
    )
    session = event["event"]["session"]
    assert (session["starts_at"], session["ends_at"]) == (None, None)
    assert "date to be set" in event["entry"]["note"]

    wheel = await program(client, headers, price=4000)
    tbd = await post(client, headers, "/studio/sessions", program_id=wheel["id"])
    assert tbd["starts_at"] is None
    await post(client, headers, f"/studio/sessions/{tbd['id']}/bookings", name="Ana")

    overview = await get(client, headers, "/studio/overview")
    assert {s["id"] for s in overview["to_schedule"]} == {session["id"], tbd["id"]}
    waiting = await get(client, headers, "/studio/sessions", scheduled="false")
    assert {s["id"] for s in waiting} == {session["id"], tbd["id"]}
    everything = await get(client, headers, "/studio/sessions")
    assert everything[-1]["starts_at"] is None  # to schedule come last

    # Ana's profile has it ahead
    [ana] = await get(client, headers, "/studio/clients", q="Ana")
    assert ana["stats"]["upcoming"] == 1

    # Setting the date is an edit: the program's length, no "moved from"
    dated = await patch(
        client, headers, f"/studio/sessions/{session['id']}", starts_at="2026-12-12T11:00:00"
    )
    assert dated["starts_at"] == "2026-12-12T11:00:00+01:00"
    assert dated["ends_at"] == "2026-12-12T13:00:00+01:00"
    assert dated["rescheduled_from"] is None
    overview = await get(client, headers, "/studio/overview", **{"from": "2026-12-12"})
    assert [s["id"] for s in overview["sessions"]] == [session["id"]]
    assert [s["id"] for s in overview["to_schedule"]] == [tbd["id"]]

    # And back to "to be set"
    undated = await patch(client, headers, f"/studio/sessions/{session['id']}", starts_at=None)
    assert (undated["starts_at"], undated["ends_at"]) == (None, None)

    # A course's sessions have dates
    course = await program(client, headers, name="Ceramics course", kind="course")
    refused = await post(client, headers, "/studio/sessions", 422, program_id=course["id"])
    assert refused["detail"] == "A session of Ceramics course (a course) needs its date"


# --- 9. A total above the seats -----------------------------------------------------------


async def test_a_total_above_the_price_raises_the_price_per_seat(client, headers):
    wheel = await program(client, headers, price=4000, child_price=2500)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")
    group = (
        await post(
            client,
            headers,
            f"/studio/sessions/{found['id']}/bookings",
            name="Jovana",
            adults=2,
            children=1,
            total=15000,
        )
    )["booking"]
    assert (group["adult_price"], group["child_price"], group["total"]) == (5000, 5000, 15000)
    odd = await patch(client, headers, f"/studio/bookings/{group['id']}", total=10000)
    assert odd["booking"]["total"] == 10000  # below: a discount
    assert odd["booking"]["discount_amount"] == 5000
    # Not divisible: the seats round up to the para, the cents over are off
    three = await patch(client, headers, f"/studio/bookings/{group['id']}", total=16000)
    assert (three["booking"]["adult_price"], three["booking"]["total"]) == (5333.34, 16000)
    assert three["booking"]["discount_amount"] == 0.02

    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    block = (
        await post(
            client,
            headers,
            "/studio/enrollments",
            name="Ljiljana",
            members=[{"name": "Tara"}, {"name": "Lena"}],
            program_id=course["id"],
            total=20000,
        )
    )["enrollment"]
    assert (block["price"], block["total"], block["discount_amount"]) == (10000, 20000, None)


# --- 12. Money bounds ---------------------------------------------------------------------


async def test_money_lines_respect_what_they_pay_for(client, headers):
    accounts, categories = await book(client, headers)
    jar = accounts["Cash jar"]["id"]
    workshop = categories["Workshop"]["id"]
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")
    ana = (await post(client, headers, f"/studio/sessions/{found['id']}/bookings", name="Ana"))[
        "booking"
    ]

    # Overpaid: kept, and said
    paid = await post(client, headers, "/studio/payments", booking_id=ana["id"], amount=5000)
    assert paid["warning"] == "1 000 RSD more than this booking costs has been paid"
    line = await entry(
        client,
        headers,
        kind="income",
        amount=500,
        account_id=jar,
        category_id=workshop,
        booking_id=ana["id"],
    )
    assert line["warning"] == "1 500 RSD more than this booking costs has been paid"

    # A refund through Money is capped too
    refused = await entry(
        client,
        headers,
        422,
        kind="refund",
        amount=6000,
        account_id=jar,
        category_id=workshop,
        booking_id=ana["id"],
    )
    assert refused["detail"] == "5 500 RSD was paid for this booking — at most that can go back"
    # A payment is in the studio's book
    refused = await entry(
        client,
        headers,
        422,
        kind="income",
        amount=500,
        account_id=jar,
        category_id=workshop,
        booking_id=ana["id"],
        book="radnja",
    )
    assert refused["detail"] == "A payment for a booking is in the studio's book"

    # A course class is paid on its block
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    lesson = await new_session(client, headers, course["id"], "2026-12-08T18:00:00")
    await post(
        client,
        headers,
        "/studio/enrollments",
        name="Tara",
        program_id=course["id"],
        first_session_id=lesson["id"],
    )
    roster = await get(client, headers, f"/studio/sessions/{lesson['id']}")
    refused = await entry(
        client,
        headers,
        422,
        kind="income",
        amount=9000,
        account_id=jar,
        category_id=workshop,
        booking_id=roster["bookings"][0]["id"],
    )
    assert "course block" in refused["detail"]


# --- 13. An event's seats -----------------------------------------------------------------


async def test_a_kids_party_has_no_phantom_adult(client, headers):
    party = await program(client, headers, name="Birthday", kind="event", price=2500)
    event = await post(
        client,
        headers,
        "/studio/events",
        program_id=party["id"],
        starts_at="2026-12-12T11:00:00",
        name="Lena's mum",
        children=10,
        payer_attends=False,
    )
    booking = event["event"]["booking"]
    assert (booking["adults"], booking["children"], booking["total"]) == (0, 10, 25000)


# --- 15. A missing category is made, not guessed ------------------------------------------


async def test_a_payment_with_its_category_gone_makes_it_again(client, headers):
    _, categories = await book(client, headers)
    await patch(
        client, headers, f"/money/categories/{categories['Workshop']['id']}", name="Radionica"
    )
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-12-10T18:00:00")
    result = await post(
        client, headers, f"/studio/sessions/{found['id']}/bookings", name="Ana", payment={}
    )
    _, categories = await book(client, headers)
    names = {c["id"]: c["name"] for c in categories.values()}
    assert names[result["entry"]["category_id"]] == "Workshop"
    assert "Radionica" in categories  # hers stays as it is


# --- 16. The first version's "pay" is today's payment -------------------------------------


async def test_the_old_pay_is_a_payment_dated_today(client, headers):
    wheel = await program(client, headers, price=4000)
    found = await new_session(client, headers, wheel["id"], "2026-10-10T18:00:00")
    ana = (await post(client, headers, f"/studio/sessions/{found['id']}/bookings", name="Ana"))[
        "booking"
    ]
    paid = await post(client, headers, f"/studio/bookings/{ana['id']}/pay", 200)
    assert paid["entry"]["date"] == clock.today().isoformat()


# --- 17. Nits -----------------------------------------------------------------------------


async def test_an_accounts_currency_stays_once_it_has_lines(client, headers):
    accounts, categories = await book(client, headers)
    jar = accounts["Cash jar"]["id"]
    await patch(client, headers, f"/money/accounts/{jar}", currency="EUR")  # empty: fine
    await patch(client, headers, f"/money/accounts/{jar}", currency="RSD")
    await entry(
        client,
        headers,
        kind="income",
        amount=4000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
    )
    refused = await patch(client, headers, f"/money/accounts/{jar}", 422, currency="EUR")
    assert refused["detail"].startswith("Cash jar has 1 entry in RSD")


async def test_someone_joins_a_course_block(client, headers):
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    series = await post(
        client,
        headers,
        "/studio/sessions/series",
        program_id=course["id"],
        starts_at="2026-11-03T18:00:00",
        count=4,
    )
    block = (
        await post(
            client,
            headers,
            "/studio/enrollments",
            name="Ljiljana",
            program_id=course["id"],
            first_session_id=series[0]["id"],
        )
    )["enrollment"]
    # The first class happened before her sister joined
    await post(client, headers, f"/studio/sessions/{series[0]['id']}/attended", 200)
    joined = (
        await post(
            client, headers, f"/studio/enrollments/{block['id']}/members", members=[{"name": "Ana"}]
        )
    )["enrollment"]
    assert joined["total"] == 18000
    ana = next(m for m in joined["members"] if m["name"] == "Ana")
    assert (ana["booked"], ana["to_schedule"]) == (3, 1)
    refused = await post(
        client,
        headers,
        f"/studio/enrollments/{block['id']}/members",
        409,
        members=[{"client_id": ana["client_id"]}],
    )
    assert refused["detail"] == "Ana is already on this block"


async def test_a_course_block_is_one_visit_toward_regular(client, headers):
    course = await program(client, headers, name="Ceramics course", kind="course", price=9000)
    series = await post(
        client,
        headers,
        "/studio/sessions/series",
        program_id=course["id"],
        starts_at="2026-11-03T18:00:00",
        count=4,
    )
    block = (
        await post(
            client,
            headers,
            "/studio/enrollments",
            name="Tara",
            program_id=course["id"],
            first_session_id=series[0]["id"],
        )
    )["enrollment"]
    for lesson in series:
        await post(client, headers, f"/studio/sessions/{lesson['id']}/attended", 200)
    [tara] = await get(client, headers, "/studio/clients", q="Tara")
    assert (tara["stats"]["visits"], tara["stats"]["regular"]) == (4, False)

    wheel = await program(client, headers, price=4000)
    for day in ("2026-12-01T18:00:00", "2026-12-08T18:00:00"):
        found = await new_session(client, headers, wheel["id"], day)
        await post(
            client,
            headers,
            f"/studio/sessions/{found['id']}/bookings",
            client_id=block["client"]["id"],
            status="attended",
        )
    [tara] = await get(client, headers, "/studio/clients", q="Tara")
    assert (tara["stats"]["visits"], tara["stats"]["regular"]) == (6, True)


def test_session_commits_before_the_response():
    """The session's dependency closes (recount + commit) before the response
    is sent, so a read right after a write sees it."""
    from typing import get_args

    from app.api.deps import SessionDep

    assert get_args(SessionDep)[1].scope == "function"


async def test_a_count_made_today_leaves_later_lines_of_today_out_of_its_difference(
    client, headers
):
    """She counts the jar at noon, then takes a workshop payment in cash: the
    payment is after the counting — it moves the balance, not the count."""
    jar, categories = await _jar_with_a_payment(client, headers)
    today = clock.today().isoformat()
    before = await count(client, headers, jar, 8000, today)
    later = await entry(
        client,
        headers,
        kind="income",
        amount=3000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date=today,
    )
    assert later
    days = await counts_by_day(client, headers, jar)
    expected, counted, difference = days[today]
    assert counted == 8000 and difference == before["difference"]
    balance = await get(client, headers, "/money/balance", date=today)
    assert next(a for a in balance["accounts"] if a["account_id"] == jar)["balance"] == 11000
