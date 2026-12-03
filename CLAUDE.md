# CLAUDE.md — studio3tacke-backend

FastAPI backend for the Studio 3 tačke app (frontend: sibling repo
`../studio3tacke`). Created on 2026-12-03 from Positive Vibes' API
(`lypta-cto/positivevibes-backend` @ `c32851a`, before any theatre domain).

Runs on **port 8006** with Postgres in docker on **5438** (db name
`studio3tacke`) — offset from the other local stacks so they can all run at
once.

## Stack

Python 3.12 · FastAPI · SQLAlchemy 2 (async) + asyncpg · Alembic · Pydantic v2 ·
PyJWT · Authlib (Google OAuth) · Argon2 via pwdlib · pytest · ruff.

## Commands

```bash
docker compose up -d db            # Postgres on :5438
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/alembic upgrade head
.venv/bin/python -m app.cli seed   # first owner (local default: admin@example.com / changeme123)
.venv/bin/python -m app.cli invite EMAIL owner   # passwordless account, claimed with Google
.venv/bin/python -m app.cli dev    # http://localhost:8006 — API docs at /docs
.venv/bin/python -m app.cli secret # generate SECRET_KEY for .env
.venv/bin/python -m pytest         # runs on aiosqlite, Postgres not required
.venv/bin/python -m ruff check . && .venv/bin/python -m ruff format .
```

Migrations: `alembic revision --autogenerate -m "..."` → review → `alembic upgrade head`.
Never edit a migration that exists — add a new one. A migration keeps her
rows (move the data, don't drop it) and its downgrade works;
`tests/test_migrations.py` seeds first-version rows in a throwaway Postgres
database and runs upgrade → `alembic check` → downgrade → upgrade (skipped
when Postgres on :5438 is not up).

## Layout

Layers: `app/models` → `app/schemas` → `app/api/routes` → `app/services`.

- **auth / oauth** — JWT access token (15 min, response body → frontend memory)
  + rotating refresh token (30 days, httpOnly cookie scoped to `/api/v1/auth`,
  only a SHA-256 hash stored). Sessions are rows in `refresh_tokens`, which is
  what makes logout and the Settings session list real.
- **users** — the reference CRUD pattern for new routers. Ranked roles
  `viewer < member < admin < owner` (`Role.can`); the frontend `can(role)`
  helper mirrors it — keep the two in step.
- **workspace** — workspace branding/rename served to the frontend shell.
- **money** — the studio's cash book (`/money/*`): accounts (Cash jar, Bank
  account — seeded on first read; kinds cash / bank / wallet / other),
  categories (seeded in English; an expense has a **group**: fixed, variable,
  materials, marketing, payouts, other), entries (income / expense /
  transfer / **refund**), each in a **book** (`studio` or `radnja` — the
  shop; accounts are physical and hold both). An entry can point at what it
  pays for (`booking_id`, `enrollment_id`, `voucher_id`, `sale_id`), the
  session it was spent on (`session_id`), the client, the team member a
  payout went to, or the jar count that wrote it. The month (per book):
  balances per account and currency (`other_books` carries the other book's
  movements), income net of refunds, by category and by expense group,
  marketing, payouts per person; the year by month; `/money/balance` (where
  the money is on a day) and `/money/counts` (a counted jar: the difference
  becomes a "Count difference" line pointing at the count — it moves the
  balance and is **never income or expense**; `adjustments` in the sums).
  Counts are **worked out again on every write**: a `before_flush` listener
  notes the accounts whose lines or counts changed and a hook in
  `BEFORE_COMMIT` (`app/core/database.py`, `finish()`) rewrites their
  counts' expected / difference / line before the commit — a new route
  needs nothing, but code that commits by hand must `await finish(db)`
  first. `SessionDep` is `scope="function"` so the commit runs before the
  response is sent. A count's line is locked (only category, note, counterparty).
  Bank and "other" accounts hold only their currency (a card charge in EUR:
  `original_amount` / `original_currency`). Rules and sums in
  `app/services/money.py`; "today" is Belgrade's (`app/core/clock.py`).
- **team** — Milica, Tijana, Stefan (`/team`, seeded): who ran a session
  (`studio_session_team`, many-to-many) and who a payout went to. Profiles,
  not users.
- **studio** — programs, sessions, clients, group bookings (`/studio/*`,
  `app/api/routes/studio.py`): programs (workshop / course / event (with an
  event type) / service; adult and child price; a course's
  `classes_per_block`), sessions (`studio_sessions`, model `ClassSession`;
  stored in UTC, sent and read on Belgrade's clock; `sessions/series` makes a
  course's weeks at once; moving one with people on it keeps
  `rescheduled_from`; `starts_at` null = "date to be set", never for a
  course; cancelling one cancels its booked bookings and warns about the
  money on them), clients (people and companies; profiles, never
  accounts; stats worked out on every read), bookings (a payer, seats for
  adults and children, named attendees, prices, a discount and a total;
  moved with history, cancelled in part with a refund). **Paid is never
  stored**: it is the sum of the Money lines pointing at the thing, net of
  refunds, plus vouchers redeemed on it (`app/services/payments.py`); a
  course class shows its block's state; `no_price` when there is no total.
  The first version's `/bookings/{id}/pay` is a thin alias of
  `/studio/payments` (dated today). Over capacity and overpaying warn
  (`warning` on the result), never block. A total above the seats raises the
  seat price. Rules in `app/services/studio.py` (the database
  session is `db` there: "session" is a class session) and
  `app/services/clients.py`.
- **courses** — course blocks (`/studio/enrollments`): N classes (4 by
  default) bought at once for one or more members; each class is a booking
  pointing at the block, so used / left / to schedule are counted from them
  and a cancelled class can be made up (`app/services/enrollments.py`).
- **events** — team buildings and birthdays (`/studio/events`): a session +
  the orderer's booking + the people (its attendees, each a client profile)
  + advances in one request, made from the event type alone (the program is
  found or made); one `PATCH` edits the whole event (day, length, people,
  price, orderer, team, needs invoice, settled, status); costs are expenses
  pointing at the session; result = paid − costs (`app/services/events.py`).
- **sales** — vouchers (`/studio/vouchers`: sold = income, redeemed = no new
  money; only a paid one is redeemable; refunded in full = `refunded`;
  cancelling the booking or block frees it), sales points (the studio + shops), products and sales
  (`/studio/sales`: a piece, or a service such as kiln firing)
  (`app/services/vouchers.py`, `app/services/sales.py`).
- **payments** — `POST /studio/payments` and `POST /studio/refunds`: money
  in or back for one booking / block / voucher / sale, after the fact. The
  flows that create a thing take their payment in the same request.

  Every endpoint, shape and flow: `docs/api-v1.md`.
- **invoices** — a read-only mirror of Milica's Fakturify invoices
  (`/invoices/*`, `/integrations/fakturify/status`): `POST /invoices/sync`
  upserts by Fakturify's id, the list filters by year/month/status/q/linked,
  the PDF is streamed through (never stored), `PATCH` links an invoice to the
  Money income line it covers (`money_entry_id`, SET NULL), `/matches`
  suggests that line, `/links?month=` feeds the Money ledger's icon. The
  Fakturify client (`app/services/fakturify.py`) is **GET-only and scoped to
  her one account** — an allow-list checked before the call and again as an
  httpx request hook; keep it that way (tests in `tests/test_fakturify.py`).
  No `FAKTURIFY_*` settings → the sync and PDF answer 501, the page says
  "not connected".

Every module is defined from Milica's documents first
(`../studio3tacke/docs/vision.md`, `domain.md`).

## Who may get in

This is a private workspace, and two doors are deliberately shut:

- `POST /auth/register` returns 403 unless `SIGNUP_OPEN=true`. Accounts are
  created by an admin (`POST /users`, no password) and claimed on the person's
  first Google sign-in.
- Google sign-in only *creates* an account when the address matches
  `GOOGLE_ALLOWED_EMAILS` (comma-separated addresses, or whole domains written
  as `@domain`). Empty means Google can only sign in people who already have an
  account. Accounts that exist may always link Google.

## Conventions

- Every user-visible string in English.
- Never `git push` unless explicitly asked; run `pytest` and `ruff check` first.
- New routers follow the users router pattern (`money.py` is the domain-sized
  example): reads need a session, writes `MemberOnly`, deleting what others
  hang off `AdminOnly` (`app/api/deps.py`). New user-owned tables use
  `ondelete="CASCADE"` on `user_id`; workspace-wide rows have no owner column.
- Money is `Numeric(12, 2)` in the database and a float on the wire; sums are
  per currency, never converted (`app/schemas/common.py`).
- Product docs (vision, architecture, style, deploy runbook, changelog) live in
  the frontend repo's `docs/` — update the changelog there when work lands.

## Deploy

**Vercel** Python function (`vercel.json`: region fra1, next to the database)
+ **Azure** Postgres — database `studio3tacke` on Positive Vibes' Flexible
Server. On Vercel (`settings.ON_VERCEL`) there is no connection pool and
uploads go to `/tmp` (not durable — her files will need Azure Blob Storage).
Migrations do **not** run on deploy: `alembic upgrade head` from a laptop.
`/health` reports the database and the live commit hash.

`BACKEND_URL` in production is the **frontend's** domain
(`https://app.tritacke.com`), not `studio3tacke-backend.vercel.app`: the front rewrites
`/api/*` here, and `BACKEND_URL` is what the Google callback URL is built
from — point it at the API's own host and the refresh cookie lands on a domain the app
never reads, so sign-in fails with no error anywhere.

`DATABASE_URL` takes a provider's connection string verbatim; `Settings`
rewrites the driver and `sslmode=` itself.

Full runbook: `../studio3tacke/docs/deploy.md`.
