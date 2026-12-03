"""
Invoices from Fakturify: the not-connected state, finding her account by
PIB, a sync that can run any number of times, the read-only guard, the PDF
streamed through, the link to a Money income line, and the suggested
matches.

Fakturify is never called: an httpx MockTransport answers with the shapes
the CTO app's tests use (`cto-productivity-app-backend`,
`tests/test_fakturify_invoices.py`): `/accounts?only=all` →
`{"accounts": [{user_id, agency_pib, invoice_count}]}`,
`/accounts/{id}/invoices` → `{"invoices": [{id, number, type, status, date,
currency, amount, client, paid_on}]}`, `/accounts/{id}/invoices/{id}/pdf` →
the PDF's bytes.
"""

import datetime as dt
import json
from dataclasses import dataclass, field

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.invoice import FakturifyInvoice
from app.models.user import Role
from app.services import fakturify
from tests.test_money import book, entry, signed_in

PREFIX = settings.API_V1_PREFIX
INVOICES = f"{PREFIX}/invoices"
STATUS = f"{PREFIX}/integrations/fakturify/status"

BASE = "https://fakturify.test/api/v1/metrics"
PIB = "112233445"
HERS = "milica-user-1"


def _invoice(number: str, day: str, amount: float, client: str, **extra) -> dict:
    return {
        "id": f"inv-{number.replace('/', '-')}",
        "number": number,
        "type": "regular",
        "status": "sent",
        "date": day,
        "currency": "RSD",
        "amount": amount,
        "client": client,
        "paid_on": None,
        **extra,
    }


def _her_invoices() -> list[dict]:
    return [
        _invoice(
            "1/2026",
            "2026-10-02",
            24000,
            "Yettel d.o.o. Beograd",
            status="paid",
            paid_on="2026-10-05",
        ),
        _invoice("2/2026", "2026-11-14", 17000, "Mezulić Studio DOO"),
        _invoice("3/2026", "2026-11-20", 9000, "Pekara Kifla", status="cancelled"),
    ]


@dataclass
class FakeFakturify:
    """Answers like Fakturify and remembers every request it got."""

    accounts: list[dict] = field(
        default_factory=lambda: [
            {"user_id": "test-signup", "agency_pib": PIB, "invoice_count": 0},
            {"user_id": HERS, "agency_pib": PIB, "invoice_count": 3},
            {"user_id": "someone-else", "agency_pib": "100000001", "invoice_count": 99},
        ]
    )
    invoices: list[dict] = field(default_factory=_her_invoices)
    pdf_status: int = 200
    seen: list[httpx.Request] = field(default_factory=list)

    def paths(self) -> list[str]:
        return [request.url.raw_path.decode() for request in self.seen]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.raw_path.decode().split("?")[0].removeprefix("/api/v1/metrics")
        if request.headers.get("X-API-Key") != "fk_admin_test":
            return httpx.Response(401, json={"detail": "Invalid API key"})
        if path == "/accounts":
            return httpx.Response(200, json={"accounts": self.accounts})
        if path == f"/accounts/{HERS}/invoices":
            return httpx.Response(200, json={"invoices": self.invoices})
        if path.startswith(f"/accounts/{HERS}/invoices/") and path.endswith("/pdf"):
            if self.pdf_status != 200:
                return httpx.Response(self.pdf_status, json={"detail": "Invoice not found"})
            return httpx.Response(
                200,
                content=b"%PDF-1.4 " + path.encode() + b" " + b"x" * 70_000,
                headers={"content-type": "application/pdf"},
            )
        return httpx.Response(404, json={"detail": "Not Found"})


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch):
    """Not connected by default, the account forgotten, no network."""
    monkeypatch.setattr(settings, "FAKTURIFY_API_BASE", BASE)
    monkeypatch.setattr(settings, "FAKTURIFY_ADMIN_KEY", None)
    monkeypatch.setattr(settings, "FAKTURIFY_ACCOUNT_PIB", None)
    monkeypatch.setattr(settings, "FAKTURIFY_ACCOUNT_ID", None)
    fakturify.reset()

    def offline(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Fakturify was called: {request.method} {request.url}")

    monkeypatch.setattr(fakturify, "_transport", httpx.MockTransport(offline))
    yield
    fakturify.reset()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeFakturify:
    """Connected by PIB, to a Fakturify that answers."""
    monkeypatch.setattr(settings, "FAKTURIFY_ADMIN_KEY", "fk_admin_test")
    monkeypatch.setattr(settings, "FAKTURIFY_ACCOUNT_PIB", PIB)
    api = FakeFakturify()
    monkeypatch.setattr(fakturify, "_transport", httpx.MockTransport(api))
    return api


async def _sync(client: AsyncClient, headers: dict, expect: int = 200) -> dict:
    response = await client.post(f"{INVOICES}/sync", headers=headers)
    assert response.status_code == expect, response.text
    return response.json()


async def _by_number(client: AsyncClient, headers: dict) -> dict[str, dict]:
    response = await client.get(INVOICES, headers=headers)
    assert response.status_code == 200, response.text
    return {invoice["number"]: invoice for invoice in response.json()}


# --- Not connected ------------------------------------------------------------


async def test_not_connected_says_so_and_nothing_crashes(
    client: AsyncClient, session: AsyncSession
):
    headers = await signed_in(client)

    state = (await client.get(STATUS, headers=headers)).json()
    assert state["configured"] is False
    assert state["account_found"] is None
    assert state["missing"] == [
        "FAKTURIFY_ADMIN_KEY",
        "FAKTURIFY_ACCOUNT_PIB or FAKTURIFY_ACCOUNT_ID",
    ]
    assert state["last_synced_at"] is None

    response = await client.post(f"{INVOICES}/sync", headers=headers)
    assert response.status_code == 501
    assert "FAKTURIFY_ADMIN_KEY" in response.json()["detail"]

    # The mirror still reads (empty here), so earlier links never vanish
    assert (await client.get(INVOICES, headers=headers)).json() == []

    # A row from an earlier sync: its PDF needs Fakturify, so 501
    invoice = FakturifyInvoice(
        fakturify_id="x1", number="1/2026", synced_at=dt.datetime.now(dt.UTC), raw={}
    )
    session.add(invoice)
    await session.commit()
    response = await client.get(f"{INVOICES}/{invoice.id}/pdf", headers=headers)
    assert response.status_code == 501


async def test_a_key_without_a_way_to_find_her_account_is_not_connected(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "FAKTURIFY_ADMIN_KEY", "fk_admin_test")
    headers = await signed_in(client)
    state = (await client.get(STATUS, headers=headers)).json()
    assert state["configured"] is False
    assert state["missing"] == ["FAKTURIFY_ACCOUNT_PIB or FAKTURIFY_ACCOUNT_ID"]


async def test_everything_needs_a_session(client: AsyncClient):
    assert (await client.get(STATUS)).status_code == 401
    assert (await client.get(INVOICES)).status_code == 401
    assert (await client.post(f"{INVOICES}/sync")).status_code == 401


# --- Her account --------------------------------------------------------------


async def test_her_account_is_found_by_pib_once(client: AsyncClient, fake: FakeFakturify):
    headers = await signed_in(client)

    state = (await client.get(STATUS, headers=headers)).json()
    assert state["configured"] is True
    assert state["account_found"] is True
    assert state["error"] is None

    await _sync(client, headers)
    await _sync(client, headers)

    # Discovery once (the test sign-up with her PIB but no invoices loses),
    # then only her own invoices — with the key in the header
    assert fake.paths() == [
        "/api/v1/metrics/accounts?only=all",
        f"/api/v1/metrics/accounts/{HERS}/invoices?since=2020-01-01",
        f"/api/v1/metrics/accounts/{HERS}/invoices?since=2020-01-01",
    ]
    assert {request.method for request in fake.seen} == {"GET"}
    assert all(request.headers["X-API-Key"] == "fk_admin_test" for request in fake.seen)


async def test_a_configured_account_id_skips_discovery(
    client: AsyncClient, fake: FakeFakturify, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "FAKTURIFY_ACCOUNT_PIB", None)
    monkeypatch.setattr(settings, "FAKTURIFY_ACCOUNT_ID", HERS)
    headers = await signed_in(client)

    assert (await client.get(STATUS, headers=headers)).json()["account_found"] is True
    assert (await _sync(client, headers))["new"] == 3
    assert not any("/accounts?" in path for path in fake.paths())


async def test_an_unknown_pib_is_reported_not_raised(client: AsyncClient, fake: FakeFakturify):
    fake.accounts = [{"user_id": "someone-else", "agency_pib": "100000001"}]
    headers = await signed_in(client)

    state = (await client.get(STATUS, headers=headers)).json()
    assert state["account_found"] is False
    assert PIB in state["error"]

    response = await client.post(f"{INVOICES}/sync", headers=headers)
    assert response.status_code == 404


async def test_a_rejected_key_is_never_our_401(
    client: AsyncClient, fake: FakeFakturify, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "FAKTURIFY_ADMIN_KEY", "revoked")
    headers = await signed_in(client)
    response = await client.post(f"{INVOICES}/sync", headers=headers)
    # 401 would sign her out of the app
    assert response.status_code == 400
    assert "rejected the key" in response.json()["detail"]


async def test_fakturify_down_is_a_502(client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "FAKTURIFY_ADMIN_KEY", "fk_admin_test")
    monkeypatch.setattr(settings, "FAKTURIFY_ACCOUNT_ID", HERS)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(fakturify, "_transport", httpx.MockTransport(down))
    headers = await signed_in(client)
    response = await client.post(f"{INVOICES}/sync", headers=headers)
    assert response.status_code == 502


# --- Sync ---------------------------------------------------------------------


async def test_sync_upserts_and_can_run_any_number_of_times(
    client: AsyncClient, fake: FakeFakturify
):
    headers = await signed_in(client)

    first = await _sync(client, headers)
    assert (first["fetched"], first["new"], first["updated"], first["unchanged"]) == (3, 3, 0, 0)

    invoices = await _by_number(client, headers)
    paid = invoices["1/2026"]
    assert paid["total"] == 24000
    assert paid["currency"] == "RSD"
    assert paid["status"] == "paid"
    assert paid["issue_date"] == "2026-10-02"
    assert paid["paid_date"] == "2026-10-05"
    assert paid["client_name"] == "Yettel d.o.o. Beograd"
    assert paid["invoice_type"] == "regular"
    assert paid["pdf_available"] is True
    assert paid["money_entry_id"] is None
    # Newest first
    assert list(invoices) == ["3/2026", "2/2026", "1/2026"]

    again = await _sync(client, headers)
    assert (again["new"], again["updated"], again["unchanged"], again["missing"]) == (0, 0, 3, 0)

    # Paid in Fakturify since; one dropped from its list; one new
    fake.invoices[1] = {**fake.invoices[1], "status": "paid", "paid_on": "2026-11-20"}
    fake.invoices.pop(2)
    fake.invoices.append(
        _invoice(
            "4/2026", "2026-12-01", 5000, "Kafana", client_pib="101010101", due_date="2026-12-15"
        )
    )
    third = await _sync(client, headers)
    assert (third["new"], third["updated"], third["unchanged"], third["missing"]) == (1, 1, 1, 1)

    invoices = await _by_number(client, headers)
    assert invoices["2/2026"]["status"] == "paid"
    assert invoices["2/2026"]["paid_date"] == "2026-11-20"
    # Kept: a link may hang off it
    assert "3/2026" in invoices
    assert invoices["4/2026"]["client_pib"] == "101010101"
    assert invoices["4/2026"]["due_date"] == "2026-12-15"

    detail = (await client.get(f"{INVOICES}/{invoices['4/2026']['id']}", headers=headers)).json()
    assert detail["raw"]["client"] == "Kafana"

    state = (await client.get(STATUS, headers=headers)).json()
    assert state["invoice_count"] == 4
    assert state["last_synced_at"] is not None


async def test_syncing_takes_a_member(
    client: AsyncClient, session: AsyncSession, fake: FakeFakturify
):
    headers = await signed_in(client, session, role=Role.VIEWER)
    assert (await client.post(f"{INVOICES}/sync", headers=headers)).status_code == 403
    assert fake.seen == []


async def test_filters(client: AsyncClient, fake: FakeFakturify):
    headers = await signed_in(client)
    await _sync(client, headers)

    async def numbers(**params) -> list[str]:
        response = await client.get(INVOICES, params=params, headers=headers)
        assert response.status_code == 200, response.text
        return [invoice["number"] for invoice in response.json()]

    assert await numbers(year=2026, month=11) == ["3/2026", "2/2026"]
    assert await numbers(year=2025) == []
    assert await numbers(status="paid") == ["1/2026"]
    assert await numbers(q="yettel") == ["1/2026"]
    assert await numbers(q="2/20") == ["2/2026"]
    assert await numbers(linked=True) == []
    assert len(await numbers(linked=False)) == 3
    response = await client.get(INVOICES, params={"month": 11}, headers=headers)
    assert response.status_code == 422


# --- The read-only guard ------------------------------------------------------


def test_the_guard_allows_three_reads_and_nothing_else(monkeypatch: pytest.MonkeyPatch):
    allowed = fakturify.allowed

    # Before her account is known: only discovery
    assert allowed("GET", "/accounts", {"only": "all"})
    assert not allowed("GET", f"/accounts/{HERS}/invoices")

    fakturify.remember_account(HERS)
    assert allowed("GET", f"/accounts/{HERS}/invoices", {"since": "2020-01-01"})
    assert allowed("GET", f"/accounts/{HERS}/invoices/inv-1/pdf")
    assert allowed("GET", f"/accounts/{HERS}/invoices/inv-8%2F2026/pdf")

    # Never anything but GET
    for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        assert not allowed(method, f"/accounts/{HERS}/invoices")
        assert not allowed(method, "/accounts")
    # Never another account, never anything else of hers
    assert not allowed("GET", "/accounts/someone-else/invoices")
    assert not allowed("GET", "/accounts/someone-else/invoices/inv-1/pdf")
    assert not allowed("GET", f"/accounts/{HERS}")
    assert not allowed("GET", f"/accounts/{HERS}/special")
    assert not allowed("GET", f"/accounts/{HERS}/invoices/inv-1")
    assert not allowed("GET", f"/accounts/{HERS}/invoices/../../someone-else/invoices")
    assert not allowed("GET", f"/accounts/{HERS}/invoices/../pdf")
    assert not allowed("GET", f"/accounts/{HERS}/invoices/inv-1/pdf/x")
    assert not allowed("GET", "/overview")
    assert not allowed("GET", "/subscriptions")
    # Nor a parameter the call does not use
    assert not allowed("GET", "/accounts", {"only": "all", "include_test": "true"})
    assert not allowed("GET", f"/accounts/{HERS}/invoices", {"since": "x", "user": "y"})
    assert not allowed("GET", f"/accounts/{HERS}/invoices/inv-1/pdf", {"x": "1"})

    # Her id configured: discovery (which lists every account) is refused too
    monkeypatch.setattr(settings, "FAKTURIFY_ACCOUNT_ID", HERS)
    assert not allowed("GET", "/accounts", {"only": "all"})
    assert allowed("GET", f"/accounts/{HERS}/invoices", {"since": "2020-01-01"})


async def test_a_refused_call_never_leaves_the_server(fake: FakeFakturify):
    fakturify.remember_account(HERS)

    with pytest.raises(fakturify.FakturifyRefused):
        await fakturify.request("POST", f"/accounts/{HERS}/invoices")
    with pytest.raises(fakturify.FakturifyRefused):
        await fakturify.request("DELETE", "/accounts/someone-else")
    with pytest.raises(fakturify.FakturifyRefused):
        await fakturify.request("GET", "/accounts/someone-else/invoices")
    with pytest.raises(fakturify.FakturifyRefused):
        await fakturify.open_pdf("someone-else", "inv-1")

    # The client itself carries the guard: grabbing it directly is no way round
    async with fakturify.client() as http:
        with pytest.raises(fakturify.FakturifyRefused):
            await http.post(f"/accounts/{HERS}/special", json={"reason": "x"})
        with pytest.raises(fakturify.FakturifyRefused):
            await http.delete(f"/accounts/{HERS}")
        with pytest.raises(fakturify.FakturifyRefused):
            await http.get("/accounts/someone-else/invoices")
        with pytest.raises(fakturify.FakturifyRefused):
            await http.get(f"{BASE.replace('/metrics', '')}/admin/users")
        with pytest.raises(fakturify.FakturifyRefused):
            await http.get("https://elsewhere.test/api/v1/metrics/accounts")

    assert fake.seen == []

    # …while the allowed read goes through
    invoices = await fakturify.list_invoices(HERS, since="2020-01-01")
    assert len(invoices) == 3
    assert len(fake.seen) == 1


async def test_an_invoice_id_cannot_walk_out_of_her_account(fake: FakeFakturify):
    fakturify.remember_account(HERS)
    # Encoded into one segment, so it stays a (strangely named) invoice of hers
    pdf = await fakturify.open_pdf(HERS, "../../someone-else/invoices/inv-1")
    await pdf.close()
    [request] = fake.seen
    assert request.url.raw_path.decode() == (
        f"/api/v1/metrics/accounts/{HERS}/invoices/..%2F..%2Fsomeone-else%2Finvoices%2Finv-1/pdf"
    )
    # A bare ".." as the id is refused outright
    with pytest.raises(fakturify.FakturifyRefused):
        await fakturify.open_pdf(HERS, "..")
    assert len(fake.seen) == 1


# --- The PDF ------------------------------------------------------------------


async def test_the_pdf_is_streamed_through(client: AsyncClient, fake: FakeFakturify):
    headers = await signed_in(client)
    await _sync(client, headers)
    invoice = (await _by_number(client, headers))["1/2026"]

    response = await client.get(f"{INVOICES}/{invoice['id']}/pdf", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == (
        'inline; filename="Invoice 1-2026 Yettel d.o.o. Beograd.pdf"'
    )
    assert response.content.startswith(b"%PDF-1.4 ")
    assert len(response.content) > 70_000
    assert fake.paths()[-1] == f"/api/v1/metrics/accounts/{HERS}/invoices/inv-1-2026/pdf"
    assert fake.seen[-1].method == "GET"

    fake.pdf_status = 404
    response = await client.get(f"{INVOICES}/{invoice['id']}/pdf", headers=headers)
    assert response.status_code == 404
    assert response.json()["detail"] == "Invoice not found"


# --- Linking to Money ---------------------------------------------------------


async def test_an_invoice_links_to_the_income_line_it_covers(
    client: AsyncClient, session: AsyncSession, fake: FakeFakturify
):
    headers = await signed_in(client)
    accounts, categories = await book(client, headers)
    await _sync(client, headers)
    invoice = (await _by_number(client, headers))["1/2026"]

    income = await entry(
        client,
        headers,
        date="2026-10-05",
        kind="income",
        amount=24000,
        account_id=accounts["Bank account"]["id"],
        category_id=categories["Team building"]["id"],
        counterparty="Yettel",
        needs_invoice=True,
    )
    expense = await entry(
        client,
        headers,
        date="2026-10-05",
        kind="expense",
        amount=3100,
        account_id=accounts["Cash jar"]["id"],
        category_id=categories["Ads"]["id"],
    )

    url = f"{INVOICES}/{invoice['id']}"
    response = await client.patch(url, json={"money_entry_id": income["id"]}, headers=headers)
    assert response.status_code == 200, response.text
    linked = response.json()
    assert linked["money_entry_id"] == income["id"]
    assert linked["money_entry"]["amount"] == 24000
    assert linked["money_entry"]["counterparty"] == "Yettel"

    # The Money ledger asks which of the month's lines have an invoice
    links = await client.get(f"{INVOICES}/links", params={"month": "2026-10"}, headers=headers)
    assert links.json() == [
        {
            "money_entry_id": income["id"],
            "invoice_id": invoice["id"],
            "number": "1/2026",
            "status": "paid",
        }
    ]
    other = await client.get(f"{INVOICES}/links", params={"month": "2026-11"}, headers=headers)
    assert other.json() == []

    listed = await client.get(INVOICES, params={"linked": True}, headers=headers)
    assert [row["number"] for row in listed.json()] == ["1/2026"]

    # A sync leaves the link alone
    assert (await _sync(client, headers))["unchanged"] == 3
    assert (await _by_number(client, headers))["1/2026"]["money_entry_id"] == income["id"]

    # Only money that came in
    response = await client.patch(url, json={"money_entry_id": expense["id"]}, headers=headers)
    assert response.status_code == 422
    response = await client.patch(
        url, json={"money_entry_id": "00000000-0000-0000-0000-000000000000"}, headers=headers
    )
    assert response.status_code == 404

    # Unlink, link again, then delete the line: the invoice stays, unlinked
    response = await client.patch(url, json={"money_entry_id": None}, headers=headers)
    assert response.json()["money_entry"] is None
    await client.patch(url, json={"money_entry_id": income["id"]}, headers=headers)
    deleted = await client.delete(f"{PREFIX}/money/entries/{income['id']}", headers=headers)
    assert deleted.status_code == 200
    session.expire_all()
    row = await session.scalar(select(FakturifyInvoice).where(FakturifyInvoice.number == "1/2026"))
    assert row is not None
    assert row.money_entry_id is None


async def test_linking_takes_a_member(
    client: AsyncClient, session: AsyncSession, fake: FakeFakturify
):
    member = await signed_in(client)
    await _sync(client, member)
    invoice = (await _by_number(client, member))["1/2026"]
    viewer = await signed_in(client, session, role=Role.VIEWER, email="viewer@example.com")
    response = await client.patch(
        f"{INVOICES}/{invoice['id']}", json={"money_entry_id": None}, headers=viewer
    )
    assert response.status_code == 403


# --- Matches ------------------------------------------------------------------


async def test_matches_suggest_the_likely_income_lines(client: AsyncClient, fake: FakeFakturify):
    headers = await signed_in(client)
    accounts, categories = await book(client, headers)
    bank = accounts["Bank account"]["id"]
    workshop = categories["Workshop"]["id"]
    await _sync(client, headers)
    invoices = await _by_number(client, headers)

    async def income(day: str, amount: float, who: str | None, **extra) -> dict:
        return await entry(
            client,
            headers,
            date=day,
            kind="income",
            amount=amount,
            account_id=extra.pop("account_id", bank),
            category_id=workshop,
            counterparty=who,
            **extra,
        )

    best = await income("2026-10-05", 24000, "Yettel", needs_invoice=True)
    same_amount = await income("2026-10-20", 24000, "Lara")
    same_name = await income("2026-10-12", 12000, None, note="avans yettel tim bilding")
    await income("2026-10-05", 23000, "Lara")  # neither
    jar = accounts["Cash jar"]["id"]
    await income("2026-10-05", 24000, "Yettel", currency="EUR", account_id=jar)  # other currency
    await income("2026-05-01", 24000, "Yettel")  # long before
    # Already the other invoice's line
    taken = await income("2026-10-06", 24000, "Yettel")
    await client.patch(
        f"{INVOICES}/{invoices['2/2026']['id']}",
        json={"money_entry_id": taken["id"]},
        headers=headers,
    )

    response = await client.get(f"{INVOICES}/{invoices['1/2026']['id']}/matches", headers=headers)
    assert response.status_code == 200, response.text
    found = response.json()
    assert [match["entry"]["id"] for match in found] == [
        best["id"],
        same_amount["id"],
        same_name["id"],
    ]
    assert found[0]["reasons"] == [
        "same amount",
        "client's name",
        "marked paid that day",
        "needs an invoice",
    ]
    assert found[1]["reasons"] == ["same amount"]
    assert found[2]["reasons"] == ["client's name"]
    assert found[0]["score"] > found[1]["score"] > found[2]["score"]


def test_invoice_payload_round_trips_as_json():
    # raw is stored as JSON: the fixture must survive it unchanged
    assert json.loads(json.dumps(_her_invoices())) == _her_invoices()
