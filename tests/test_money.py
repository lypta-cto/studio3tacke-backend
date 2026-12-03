"""
Money — the cash book the way Milica keeps it in her Notes: "+8000 radionica"
into the jar, "-3100 reklame", "podigla 10000" from the bank into the jar,
"-40e reklame". Entries, transfers that move money without being income or
expense, balances carried from month to month, sums per currency that are
never converted, and categories that cannot be deleted while in use.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import settings
from app.models.user import Role, User

PREFIX = settings.API_V1_PREFIX
MONEY = f"{PREFIX}/money"


async def signed_in(
    client: AsyncClient,
    session: AsyncSession | None = None,
    role: Role | None = None,
    email: str = "milica@example.com",
) -> dict[str, str]:
    """Registers someone (a member) and returns their auth header; with a
    role, they are given it first."""
    response = await client.post(
        f"{PREFIX}/auth/register",
        json={"email": email, "password": "supersecret1", "full_name": "Milica"},
    )
    assert response.status_code == 201, response.text
    if role is not None:
        assert session is not None
        user = await session.scalar(select(User).where(User.email == email))
        user.role = role
        await session.commit()
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def book(client: AsyncClient, headers: dict) -> tuple[dict, dict]:
    """The seeded accounts and categories, by name."""
    accounts = (await client.get(f"{MONEY}/accounts", headers=headers)).json()
    categories = (await client.get(f"{MONEY}/categories", headers=headers)).json()
    return (
        {a["name"]: a for a in accounts},
        {c["name"]: c for c in categories},
    )


async def entry(client: AsyncClient, headers: dict, expect: int = 201, **fields) -> dict:
    response = await client.post(f"{MONEY}/entries", json=fields, headers=headers)
    assert response.status_code == expect, response.text
    return response.json()


async def summary(client: AsyncClient, headers: dict, month: str) -> dict:
    response = await client.get(f"{MONEY}/summary", params={"month": month}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def account_row(data: dict, name: str, currency: str = "RSD") -> dict:
    return next(a for a in data["accounts"] if a["name"] == name and a["currency"] == currency)


def totals(data: dict, currency: str = "RSD") -> dict:
    return next(t for t in data["totals"] if t["currency"] == currency)


@pytest.fixture
async def ready(client: AsyncClient):
    headers = await signed_in(client)
    accounts, categories = await book(client, headers)
    return headers, accounts, categories


# --- Defaults ----------------------------------------------------------------


async def test_the_book_opens_with_a_jar_a_bank_account_and_her_categories(client, ready):
    headers, accounts, categories = ready

    assert list(accounts) == ["Cash jar", "Bank account"]
    assert accounts["Cash jar"]["kind"] == "cash"
    assert accounts["Bank account"]["kind"] == "bank"
    assert accounts["Cash jar"]["currency"] == "RSD"
    assert accounts["Cash jar"]["opening_balance"] == 0

    income = [c["name"] for c in categories.values() if c["direction"] == "income"]
    expense = [c["name"] for c in categories.values() if c["direction"] == "expense"]
    assert income[:3] == ["Workshop", "Course", "Voucher"]
    assert "Team building" in income
    assert expense[0] == "Rent"
    assert "Team payouts (Tijana, Stefan)" in expense
    assert len(expense) == 14

    # Seeded once: a second visit adds nothing
    again, _ = await book(client, headers)
    assert len(again) == 2


# --- The rules an entry follows --------------------------------------------------


async def test_income_lands_today_in_the_accounts_currency(client, ready):
    headers, accounts, categories = ready

    body = await entry(
        client,
        headers,
        kind="income",
        amount=8000,
        account_id=accounts["Cash jar"]["id"],
        category_id=categories["Workshop"]["id"],
        counterparty="  Lara ",
    )

    assert body["date"] == clock.today().isoformat()
    assert body["currency"] == "RSD"
    assert body["amount"] == 8000
    assert body["counterparty"] == "Lara"
    assert body["created_by_id"]


@pytest.mark.parametrize(
    ("fields", "detail"),
    [
        ({"kind": "income", "amount": 0}, None),
        ({"kind": "income", "amount": -5}, None),
        ({"kind": "income"}, "Pick a category"),
        ({"kind": "income", "category": "Rent"}, "is an expense category"),
        ({"kind": "expense", "category": "Workshop"}, "is an income category"),
        ({"kind": "expense", "category": "Rent", "to": "Bank account"}, "Only a transfer"),
        ({"kind": "transfer"}, "needs the account"),
        ({"kind": "transfer", "to": "Cash jar"}, "from one account to another"),
        ({"kind": "transfer", "to": "Bank account", "category": "Rent"}, "no category"),
        ({"kind": "income", "category": "Workshop", "date": "2025-06-30"}, "opens on"),
    ],
)
async def test_lines_that_do_not_add_up_are_refused(client, ready, fields, detail):
    headers, accounts, categories = ready
    body = {
        "kind": fields["kind"],
        "amount": fields.get("amount", 1000),
        "account_id": accounts["Cash jar"]["id"],
    }
    if "category" in fields:
        body["category_id"] = categories[fields["category"]]["id"]
    if "to" in fields:
        body["to_account_id"] = accounts[fields["to"]]["id"]
    if "date" in fields:
        body["date"] = fields["date"]

    response = await client.post(f"{MONEY}/entries", json=body, headers=headers)

    assert response.status_code == 422, response.text
    if detail:
        assert detail in response.json()["detail"]


async def test_needs_invoice_only_sticks_to_income(client, ready):
    headers, accounts, categories = ready
    jar = accounts["Cash jar"]["id"]

    company = await entry(
        client,
        headers,
        kind="income",
        amount=24000,
        account_id=accounts["Bank account"]["id"],
        category_id=categories["Team building"]["id"],
        counterparty="Firma",
        needs_invoice=True,
    )
    ads = await entry(
        client,
        headers,
        kind="expense",
        amount=3100,
        account_id=jar,
        category_id=categories["Ads"]["id"],
        needs_invoice=True,
    )

    assert company["needs_invoice"] is True
    assert ads["needs_invoice"] is False


async def test_an_edit_that_changes_the_kind_follows_the_rules(client, ready):
    headers, accounts, categories = ready
    line = await entry(
        client,
        headers,
        kind="expense",
        amount=10000,
        account_id=accounts["Bank account"]["id"],
        category_id=categories["Other expense"]["id"],
    )

    # It was really a withdrawal into the jar ("podigla"): the category goes
    response = await client.patch(
        f"{MONEY}/entries/{line['id']}",
        json={"kind": "transfer", "to_account_id": accounts["Cash jar"]["id"]},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["category_id"] is None

    # Back to income with no category: refused, and nothing of it is kept
    response = await client.patch(
        f"{MONEY}/entries/{line['id']}", json={"kind": "income"}, headers=headers
    )
    assert response.status_code == 422
    kept = (await client.get(f"{MONEY}/entries/{line['id']}", headers=headers)).json()
    assert kept["kind"] == "transfer"


async def test_archived_accounts_and_categories_take_no_new_lines(client, ready):
    headers, accounts, categories = ready
    jar = accounts["Cash jar"]["id"]
    old = await entry(
        client,
        headers,
        kind="expense",
        amount=600,
        account_id=jar,
        category_id=categories["Food & coffee"]["id"],
    )
    await client.patch(
        f"{MONEY}/categories/{categories['Food & coffee']['id']}",
        json={"archived": True},
        headers=headers,
    )

    response = await client.post(
        f"{MONEY}/entries",
        json={
            "kind": "expense",
            "amount": 900,
            "account_id": jar,
            "category_id": categories["Food & coffee"]["id"],
        },
        headers=headers,
    )
    assert response.status_code == 422
    assert "archived" in response.json()["detail"]

    # A line already in it can still be corrected
    response = await client.patch(
        f"{MONEY}/entries/{old['id']}", json={"amount": 700}, headers=headers
    )
    assert response.status_code == 200, response.text


async def test_an_opening_date_cannot_move_past_entries(client, ready):
    headers, accounts, categories = ready
    jar = accounts["Cash jar"]["id"]
    await entry(
        client,
        headers,
        kind="income",
        amount=6000,
        account_id=jar,
        category_id=categories["Voucher"]["id"],
        date="2025-07-10",
    )

    response = await client.patch(
        f"{MONEY}/accounts/{jar}", json={"opening_date": "2025-08-01"}, headers=headers
    )
    assert response.status_code == 422
    assert "2025-07-10" in response.json()["detail"]

    jar_now = next(
        a for a in (await client.get(f"{MONEY}/accounts", headers=headers)).json() if a["id"] == jar
    )
    assert jar_now["opening_date"] == "2025-07-01"


# --- Balances, month to month --------------------------------------------------


async def test_transfers_move_money_and_balances_carry_across_months(client, ready):
    """October: the bank opens with 20 000; a workshop pays 8 000 into the
    jar, 3 100 of ads go out of it, she withdraws 10 000 from the bank into
    the jar ("podigla"). November: rent 13 100 from the jar, a voucher
    4 000 in."""
    headers, accounts, categories = ready
    jar, bank = accounts["Cash jar"]["id"], accounts["Bank account"]["id"]

    response = await client.patch(
        f"{MONEY}/accounts/{bank}",
        json={"opening_balance": 20000, "opening_date": "2026-10-01"},
        headers=headers,
    )
    assert response.status_code == 200, response.text

    def line(**fields):
        return entry(client, headers, **fields)

    await line(
        kind="income",
        amount=8000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-10-05",
    )
    await line(
        kind="expense",
        amount=3100,
        account_id=jar,
        category_id=categories["Ads"]["id"],
        date="2026-10-12",
    )
    await line(kind="transfer", amount=10000, account_id=bank, to_account_id=jar, date="2026-10-20")
    await line(
        kind="expense",
        amount=13100,
        account_id=jar,
        category_id=categories["Rent"]["id"],
        date="2026-11-01",
    )
    await line(
        kind="income",
        amount=4000,
        account_id=jar,
        category_id=categories["Voucher"]["id"],
        date="2026-11-15",
    )

    october = await summary(client, headers, "2026-10")
    jar_oct = account_row(october, "Cash jar")
    bank_oct = account_row(october, "Bank account")
    assert jar_oct == {
        **jar_oct,
        "opening": 0,
        "income": 8000,
        "expense": 3100,
        "transfers_in": 10000,
        "transfers_out": 0,
        "closing": 14900,
    }
    assert bank_oct == {
        **bank_oct,
        "opening": 20000,
        "income": 0,
        "expense": 0,
        "transfers_in": 0,
        "transfers_out": 10000,
        "closing": 10000,
    }
    # The withdrawal is neither income nor expense
    assert totals(october) == {
        "currency": "RSD",
        "opening": 20000,
        "income": 8000,
        "expense": 3100,
        "net": 4900,
        "payouts": 0,
        "net_before_payouts": 4900,
        "closing": 24900,
        "refunds": 0,
        "other_books": 0,
        "adjustments": 0,
    }

    november = await summary(client, headers, "2026-11")
    assert account_row(november, "Cash jar")["opening"] == 14900
    assert account_row(november, "Cash jar")["closing"] == 14900 - 13100 + 4000
    assert account_row(november, "Bank account")["opening"] == 10000
    assert totals(november)["opening"] == 24900
    assert totals(november)["closing"] == 24900 - 13100 + 4000

    # Before the bank's book opened, it is not there; the jar opened in July 2025
    september = await summary(client, headers, "2026-09")
    assert [a["name"] for a in september["accounts"]] == ["Cash jar"]


async def test_currencies_are_summed_apart_and_never_converted(client, ready):
    headers, accounts, categories = ready
    jar = accounts["Cash jar"]["id"]

    await entry(
        client,
        headers,
        kind="income",
        amount=9000,
        account_id=jar,
        category_id=categories["Workshop"]["id"],
        date="2026-10-03",
    )
    # "-40e reklame" and "u tegli … +50e"
    await entry(
        client,
        headers,
        kind="income",
        amount=50,
        currency="eur",
        account_id=jar,
        category_id=categories["Other income"]["id"],
        date="2026-10-04",
    )
    ads = await entry(
        client,
        headers,
        kind="expense",
        amount=40,
        currency="EUR",
        account_id=jar,
        category_id=categories["Ads"]["id"],
        date="2026-10-05",
    )
    assert ads["currency"] == "EUR"

    october = await summary(client, headers, "2026-10")

    assert totals(october, "RSD")["income"] == 9000
    assert totals(october, "RSD")["expense"] == 0
    assert totals(october, "EUR") == {
        "currency": "EUR",
        "opening": 0,
        "income": 50,
        "expense": 40,
        "net": 10,
        "payouts": 0,
        "net_before_payouts": 10,
        "closing": 10,
        "refunds": 0,
        "other_books": 0,
        "adjustments": 0,
    }
    # The jar shows a line per currency, its own first
    jar_rows = [a["currency"] for a in october["accounts"] if a["name"] == "Cash jar"]
    assert jar_rows == ["RSD", "EUR"]
    assert account_row(october, "Cash jar", "EUR")["closing"] == 10

    # Carried into November in euros
    november = await summary(client, headers, "2026-11")
    assert account_row(november, "Cash jar", "EUR")["opening"] == 10


async def test_categories_break_the_month_down_with_their_share(client, ready):
    headers, accounts, categories = ready
    jar = accounts["Cash jar"]["id"]
    for amount, name in [(8000, "Workshop"), (4000, "Workshop"), (4000, "Voucher")]:
        await entry(
            client,
            headers,
            kind="income",
            amount=amount,
            account_id=jar,
            category_id=categories[name]["id"],
            date="2026-11-10",
        )
    await entry(
        client,
        headers,
        kind="expense",
        amount=2500,
        account_id=jar,
        category_id=categories["Ads"]["id"],
        date="2026-11-11",
    )
    await entry(
        client,
        headers,
        kind="income",
        amount=24000,
        account_id=accounts["Bank account"]["id"],
        category_id=categories["Team building"]["id"],
        needs_invoice=True,
        date="2026-11-12",
    )

    november = await summary(client, headers, "2026-11")
    rows = {(c["name"], c["currency"]): c for c in november["categories"]}

    assert rows[("Workshop", "RSD")]["amount"] == 12000
    assert rows[("Workshop", "RSD")]["count"] == 2
    assert rows[("Workshop", "RSD")]["share"] == pytest.approx(12000 / 40000)
    assert rows[("Ads", "RSD")]["share"] == 1
    # Income first, biggest first
    assert november["categories"][0]["name"] == "Team building"
    assert november["to_invoice"] == [{"currency": "RSD", "amount": 24000, "count": 1}]
    assert november["entry_count"] == 5


async def test_the_year_adds_up_each_month_without_transfers(client, ready):
    headers, accounts, categories = ready
    jar, bank = accounts["Cash jar"]["id"], accounts["Bank account"]["id"]
    await entry(
        client,
        headers,
        kind="income",
        amount=9000,
        account_id=jar,
        category_id=categories["Course"]["id"],
        date="2026-02-03",
    )
    await entry(
        client,
        headers,
        kind="expense",
        amount=9410,
        account_id=bank,
        category_id=categories["Electricity & utilities"]["id"],
        date="2026-02-20",
    )
    await entry(
        client, headers, kind="transfer", amount=10000, account_id=bank, to_account_id=jar,
        date="2026-02-21",
    )  # fmt: skip
    await entry(
        client,
        headers,
        kind="expense",
        amount=40,
        currency="EUR",
        account_id=jar,
        category_id=categories["Ads"]["id"],
        date="2026-10-02",
    )

    response = await client.get(f"{MONEY}/summary/year", params={"year": 2026}, headers=headers)
    assert response.status_code == 200, response.text
    year = response.json()

    assert [m["month"] for m in year["months"]][:2] == ["2026-01", "2026-02"]
    assert year["months"][0]["totals"] == []
    assert year["months"][1]["totals"] == [
        {
            "currency": "RSD",
            "income": 9000,
            "expense": 9410,
            "net": -410,
            "payouts": 0,
            "net_before_payouts": -410,
            "adjustments": 0,
        }
    ]
    assert year["months"][9]["totals"] == [
        {
            "currency": "EUR",
            "income": 0,
            "expense": 40,
            "net": -40,
            "payouts": 0,
            "net_before_payouts": -40,
            "adjustments": 0,
        }
    ]
    assert {t["currency"] for t in year["totals"]} == {"RSD", "EUR"}


# --- Listing and searching ---------------------------------------------------------


async def test_entries_filter_by_month_account_category_and_search(client, ready):
    headers, accounts, categories = ready
    jar, bank = accounts["Cash jar"]["id"], accounts["Bank account"]["id"]
    workshop = categories["Workshop"]["id"]
    await entry(
        client, headers, kind="income", amount=9000, account_id=jar, category_id=workshop,
        counterparty="Lara", date="2026-11-02",
    )  # fmt: skip
    await entry(
        client, headers, kind="income", amount=9000, account_id=jar, category_id=workshop,
        counterparty="Jovana", note="kurs", date="2026-11-03",
    )  # fmt: skip
    await entry(
        client, headers, kind="transfer", amount=10000, account_id=bank, to_account_id=jar,
        date="2026-11-04",
    )  # fmt: skip
    await entry(
        client, headers, kind="income", amount=9000, account_id=jar, category_id=workshop,
        counterparty="lara", date="2026-12-01",
    )  # fmt: skip

    async def ids(**params):
        response = await client.get(f"{MONEY}/entries", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    november = await ids(month="2026-11")
    assert [e["date"] for e in november] == ["2026-11-04", "2026-11-03", "2026-11-02"]
    # A transfer shows under both of its accounts
    assert len(await ids(month="2026-11", account_id=bank)) == 1
    assert len(await ids(month="2026-11", account_id=jar)) == 3
    assert len(await ids(month="2026-11", category_id=workshop)) == 2
    assert len(await ids(q="LARA")) == 2
    assert len(await ids(q="kurs")) == 1

    bad = await client.get(f"{MONEY}/entries", params={"month": "11-2026"}, headers=headers)
    assert bad.status_code == 422

    names = (
        await client.get(f"{MONEY}/counterparties", params={"q": "la"}, headers=headers)
    ).json()
    # One Lara however it was typed, the latest spelling, used twice
    assert [n["name"] for n in names] == ["lara"]
    assert names[0]["uses"] == 2
    assert names[0]["last_category_id"] == workshop


# --- Deleting -------------------------------------------------------------------------


async def test_a_category_in_use_cannot_be_deleted_only_archived(client, session, ready):
    headers, accounts, categories = ready
    admin = await signed_in(client, session, Role.ADMIN, email="luka@example.com")
    rent = categories["Rent"]["id"]
    for _ in range(2):
        await entry(
            client,
            headers,
            kind="expense",
            amount=13100,
            account_id=accounts["Cash jar"]["id"],
            category_id=rent,
        )

    response = await client.delete(f"{MONEY}/categories/{rent}", headers=admin)
    assert response.status_code == 409
    assert "2 entries" in response.json()["detail"]

    # Nor turned into income under the entries' feet
    response = await client.patch(
        f"{MONEY}/categories/{rent}", json={"direction": "income"}, headers=admin
    )
    assert response.status_code == 409

    unused = categories["Clay & glazes"]["id"]
    response = await client.delete(f"{MONEY}/categories/{unused}", headers=admin)
    assert response.status_code == 200


async def test_an_account_in_use_cannot_be_deleted(client, session, ready):
    headers, accounts, categories = ready
    admin = await signed_in(client, session, Role.ADMIN, email="luka@example.com")
    jar, bank = accounts["Cash jar"]["id"], accounts["Bank account"]["id"]
    await entry(client, headers, kind="transfer", amount=5000, account_id=jar, to_account_id=bank)

    response = await client.delete(f"{MONEY}/accounts/{bank}", headers=admin)
    assert response.status_code == 409
    assert "1 entry" in response.json()["detail"]

    wallet = (
        await client.post(
            f"{MONEY}/accounts", json={"name": "Wallet", "kind": "other"}, headers=headers
        )
    ).json()
    assert wallet["opening_date"] == clock.today().isoformat()
    response = await client.delete(f"{MONEY}/accounts/{wallet['id']}", headers=admin)
    assert response.status_code == 200


async def test_category_names_are_unique_per_direction(client, ready):
    headers, _, _ = ready

    response = await client.post(
        f"{MONEY}/categories", json={"name": "ads", "direction": "expense"}, headers=headers
    )
    assert response.status_code == 409

    response = await client.post(
        f"{MONEY}/categories", json={"name": "Fairs", "direction": "income"}, headers=headers
    )
    assert response.status_code == 201
    assert response.json()["sort_order"] > 0


# --- Who may do what ---------------------------------------------------------------


async def test_reading_needs_a_session(client):
    for path in ("/accounts", "/categories", "/entries", "/summary", "/counterparties"):
        response = await client.get(f"{MONEY}{path}")
        assert response.status_code == 401, path


async def test_a_viewer_reads_but_does_not_write(client, session, ready):
    _, accounts, categories = ready
    viewer = await signed_in(client, session, Role.VIEWER, email="viewer@example.com")

    assert (await client.get(f"{MONEY}/summary", headers=viewer)).status_code == 200
    response = await client.post(
        f"{MONEY}/entries",
        json={
            "kind": "income",
            "amount": 100,
            "account_id": accounts["Cash jar"]["id"],
            "category_id": categories["Workshop"]["id"],
        },
        headers=viewer,
    )
    assert response.status_code == 403


async def test_only_an_admin_deletes_accounts_and_categories(client, ready):
    headers, accounts, categories = ready  # a member

    response = await client.delete(
        f"{MONEY}/categories/{categories['Clay & glazes']['id']}", headers=headers
    )
    assert response.status_code == 403
    response = await client.delete(
        f"{MONEY}/accounts/{accounts['Cash jar']['id']}", headers=headers
    )
    assert response.status_code == 403

    # A member does delete an entry
    line = await entry(
        client,
        headers,
        kind="income",
        amount=4000,
        account_id=accounts["Cash jar"]["id"],
        category_id=categories["Voucher"]["id"],
    )
    response = await client.delete(f"{MONEY}/entries/{line['id']}", headers=headers)
    assert response.status_code == 200
