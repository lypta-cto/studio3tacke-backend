# Studio 3 tačke API

FastAPI backend for the [Studio 3 tačke](../studio3tacke) app — an app for
running Studio 3 tačke, Milica's ceramics studio. Auth, roles and the workspace are in place; the
domain is not, on purpose.

Python 3.12 · FastAPI · SQLAlchemy 2 (async) · Alembic · Pydantic v2 · Authlib
(Google OAuth) · Argon2 · pytest · ruff.

## Running it

```bash
cp .env.example .env
docker compose up -d db                       # Postgres on :5438
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m app.cli secret            # paste into SECRET_KEY
.venv/bin/alembic upgrade head
.venv/bin/python -m app.cli seed              # the first owner
.venv/bin/python -m app.cli dev               # http://localhost:8006, docs at /docs
```

Tests run on SQLite, so Postgres is not needed for them:

```bash
.venv/bin/python -m pytest
.venv/bin/python -m ruff check . && .venv/bin/python -m ruff format .
```

## Auth

- Access token: JWT, 15 minutes, returned in the response body and held in the
  frontend's memory only.
- Refresh token: 30 days, rotating, in an httpOnly cookie scoped to
  `/api/v1/auth`. Only its SHA-256 hash is stored, as a row in
  `refresh_tokens` — which is what makes "sign out everywhere" real.
- Roles are ranked: `viewer < member < admin < owner`.

**A private workspace, so two doors are shut.** `POST /auth/register` answers
403 unless `SIGNUP_OPEN=true`; Google sign-in only creates an account for an
address matching `GOOGLE_ALLOWED_EMAILS` (addresses, or whole domains written
as `@domain`). Accounts that already exist can always link Google. To add
somebody: `POST /users` with their email and no password, then let them sign in
with Google.

## Google sign-in

Create an OAuth client at
<https://console.cloud.google.com/apis/credentials> (Web application) and add
the redirect URI exactly:

```
http://localhost:8006/api/v1/auth/google/callback
```

Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`; leaving them blank
disables Google sign-in (those endpoints then answer 501).

## Deploy

A **Vercel** Python function (`vercel.json`: region fra1) on **Azure** Postgres.
Migrations do **not** run on deploy — run `alembic upgrade head` against Azure
from a laptop. The Dockerfile / `entrypoint.sh` are for local docker only. `/health` reports the database state
and the deployed commit. Full runbook: `../studio3tacke/docs/deploy.md`.
