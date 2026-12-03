"""
Read-only, one-account client for Fakturify (Lypta's invoicing SaaS), where
Milica issues her invoices.

Shaped like the CTO app's client (`cto-productivity-app-backend`,
`app/services/fakturify.py`): settings-based key in `X-API-Key`, Fakturify's
errors translated into this API's. One big difference: there the key sits
in Luka's own tool; here it sits in a second app, and the only key
Fakturify's per-account routes accept is the metrics *admin* key — which
can also list every account and change things. So this client can do
exactly three things, and the guard below refuses everything else before a
byte leaves the server:

- `GET /accounts?only=all` — find her account by PIB (only while
  `FAKTURIFY_ACCOUNT_ID` is not set; with it, discovery is refused too)
- `GET /accounts/{her id}/invoices?since=…` — her invoices
- `GET /accounts/{her id}/invoices/{invoice id}/pdf` — one invoice's PDF

The guard runs twice: in `request()` before the call is built, and again as
an httpx request hook on the client itself, so even code that grabbed the
client directly cannot POST, DELETE, or read another account. The proper fix
is on Fakturify's side — a read-only key scoped to one account
(`docs/deploy.md`).
"""

import re
from typing import Any
from urllib.parse import parse_qsl, quote

import httpx
from fastapi import HTTPException, status

from app.core.config import settings

# Tests swap in an httpx.MockTransport; None is the real network
_transport: httpx.AsyncBaseTransport | None = None

# Her account among Fakturify's, once found (or as configured)
_account_id: str | None = None

TIMEOUT = 20.0


class FakturifyRefused(PermissionError):
    """A call the read-only guard does not allow. Never sent."""


def reset() -> None:
    """Forget the account found by discovery (tests; a changed setting)."""
    global _account_id
    _account_id = None


def scoped_account() -> str | None:
    """The one account this client may read: configured, or found by PIB."""
    return settings.FAKTURIFY_ACCOUNT_ID or _account_id


def remember_account(account_id: str) -> None:
    global _account_id
    _account_id = account_id


def segment(value: str) -> str:
    """One path segment, so an id can never add a `/` or a `..` of its own."""
    return quote(str(value), safe="")


# --- The guard ----------------------------------------------------------------

# Query parameters each allowed path may carry; anything else is refused
_DISCOVERY_PARAMS = {"only"}
_LIST_PARAMS = {"since"}


def allowed(method: str, path: str, params: dict[str, Any] | None = None) -> bool:
    """`path` is relative to FAKTURIFY_API_BASE and already percent-encoded,
    exactly as it goes on the wire."""
    if method.upper() != "GET":
        return False
    keys = set((params or {}).keys())

    if path == "/accounts":
        # Discovery lists every account — only while we don't know hers
        return settings.FAKTURIFY_ACCOUNT_ID is None and keys <= _DISCOVERY_PARAMS

    account = scoped_account()
    if not account:
        return False
    base = f"/accounts/{re.escape(segment(account))}/invoices"
    if re.fullmatch(base, path):
        return keys <= _LIST_PARAMS
    if re.fullmatch(base + r"/[A-Za-z0-9._~%-]+/pdf", path):
        # A segment of `.` or `..` would walk out of the account
        invoice = path.split("/")[-2]
        return invoice not in {".", ".."} and not keys
    return False


def _guard(method: str, path: str, params: dict[str, Any] | None = None) -> None:
    if not allowed(method, path, params):
        raise FakturifyRefused(f"Fakturify client is read-only: {method} {path} refused")


def _base_path() -> str:
    return httpx.URL(settings.FAKTURIFY_API_BASE).raw_path.decode("ascii").rstrip("/")


async def _hook(request: httpx.Request) -> None:
    """Second lock: every request the client sends, however it was built."""
    raw = request.url.raw_path.decode("ascii")
    path, _, query = raw.partition("?")
    base = _base_path()
    if (
        not path.startswith(base + "/")
        or request.url.host != httpx.URL(settings.FAKTURIFY_API_BASE).host
    ):
        raise FakturifyRefused(f"Fakturify client is read-only: {request.url} refused")
    _guard(request.method, path[len(base) :], dict(parse_qsl(query)))


def client() -> httpx.AsyncClient:
    """A fresh client per use: a few calls per sync, and nothing shared
    between the event loops of serverless invocations."""
    base = settings.FAKTURIFY_API_BASE.rstrip("/")
    return httpx.AsyncClient(
        base_url=base,
        timeout=TIMEOUT,
        transport=_transport,
        headers={"X-API-Key": settings.FAKTURIFY_ADMIN_KEY or ""},
        event_hooks={"request": [_hook]},
    )


# --- Errors -------------------------------------------------------------------


def _unreachable(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"Fakturify is unreachable: {exc.__class__.__name__}",
    )


def _translate(response: httpx.Response) -> HTTPException:
    # A bad Fakturify key must NOT surface as our 401 — the frontend would
    # read that as an expired session and sign her out.
    if response.status_code in (401, 403):
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Fakturify rejected the key — it may be revoked or mistyped.",
        )
    if 400 <= response.status_code < 500 or response.status_code == 503:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        return HTTPException(status_code=response.status_code, detail=detail)
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"Fakturify answered with {response.status_code}",
    )


# --- Calls --------------------------------------------------------------------


async def request(method: str, path: str, *, params: dict[str, Any] | None = None) -> Any:
    """The one way to call Fakturify for JSON. `method` is a parameter only
    so the guard has something to refuse."""
    _guard(method, path, params)
    async with client() as http:
        try:
            response = await http.request(method, path, params=params)
        except httpx.HTTPError as exc:
            raise _unreachable(exc) from exc
    if not response.is_success:
        raise _translate(response)
    return response.json() if response.content else None


async def list_accounts() -> list[dict]:
    listing = await request("GET", "/accounts", params={"only": "all"})
    return (listing or {}).get("accounts", [])


async def list_invoices(account_id: str, since: str) -> list[dict]:
    listing = await request(
        "GET", f"/accounts/{segment(account_id)}/invoices", params={"since": since}
    )
    return (listing or {}).get("invoices", [])


class PdfStream:
    """An open PDF download: iterate `chunks()`, then `close()`."""

    def __init__(self, http: httpx.AsyncClient, response: httpx.Response):
        self._http = http
        self.response = response

    @property
    def content_type(self) -> str:
        return self.response.headers.get("content-type", "application/pdf")

    async def chunks(self):
        async for chunk in self.response.aiter_bytes():
            yield chunk

    async def close(self) -> None:
        await self.response.aclose()
        await self._http.aclose()


async def open_pdf(account_id: str, invoice_id: str) -> PdfStream:
    """Streams the PDF Fakturify holds — never stored here."""
    path = f"/accounts/{segment(account_id)}/invoices/{segment(invoice_id)}/pdf"
    _guard("GET", path)
    http = client()
    try:
        response = await http.send(http.build_request("GET", path), stream=True)
    except httpx.HTTPError as exc:
        await http.aclose()
        raise _unreachable(exc) from exc
    except BaseException:
        await http.aclose()
        raise
    if not response.is_success:
        await response.aread()
        await response.aclose()
        await http.aclose()
        raise _translate(response)
    return PdfStream(http, response)
