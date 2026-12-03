"""
The v1 migrations keep her data: rows written by the first version (at
c618467a5994) come through upgrade → downgrade → upgrade with their meaning.

Runs against the local Postgres (docker compose, port 5438) in a database of
its own, created and dropped here; skipped when Postgres is not there. Set
MIGRATION_TEST_DATABASE_URL to point it elsewhere.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parent.parent
ADMIN_URL = os.environ.get(
    "MIGRATION_TEST_DATABASE_URL", "postgresql://app:app@localhost:5438/postgres"
)
BASE = "c618467a5994"


async def admin_connection():
    try:
        return await asyncpg.connect(ADMIN_URL, timeout=3)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"Postgres not reachable for the migration test: {exc}")


def alembic(url: str, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": url.replace("postgresql://", "postgresql+asyncpg://")}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result


@pytest.fixture
async def database():
    admin = await admin_connection()
    name = f"migtest_{uuid.uuid4().hex[:10]}"
    await admin.execute(f'CREATE DATABASE "{name}"')
    url = ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    try:
        yield url
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


IDS = {key: uuid.uuid4() for key in (
    "wheel", "course", "ana", "firma", "marko", "session", "lesson", "jar",
    "workshop", "ads", "payouts", "paid_line", "payout_line",
    "ana_booking", "firma_booking", "marko_booking",
)}  # fmt: skip


async def seed_first_version(conn) -> None:
    i = IDS
    await conn.execute(
        """
        INSERT INTO studio_programs (id, name, kind, price, currency, duration_minutes,
                                     archived, sort_order)
        VALUES ($1, 'Wheel throwing', 'workshop', 4000, 'RSD', 120, false, 1),
               ($2, 'Ceramics course', 'course', 9000, 'RSD', 120, false, 2)
        """,
        i["wheel"],
        i["course"],
    )
    await conn.execute(
        """
        INSERT INTO studio_participants (id, name, tags, source, archived)
        VALUES ($1, 'Ana', '[]', 'Instagram', false),
               ($2, 'Firma d.o.o.', '["company", "vip"]', NULL, false),
               ($3, 'Marko', '[]', 'preporuka', false)
        """,
        i["ana"],
        i["firma"],
        i["marko"],
    )
    await conn.execute(
        """
        INSERT INTO studio_sessions (id, program_id, starts_at, ends_at, led_by, status)
        VALUES ($1, $2, '2026-11-20 17:00+00', '2026-11-20 19:00+00', 'Milica i Tijana', 'done'),
               ($3, $4, '2026-11-24 17:00+00', '2026-11-24 19:00+00', NULL, 'planned')
        """,
        i["session"],
        i["wheel"],
        i["lesson"],
        i["course"],
    )
    await conn.execute(
        """
        INSERT INTO money_accounts (id, name, kind, currency, opening_balance, opening_date,
                                    archived, sort_order)
        VALUES ($1, 'Cash jar', 'cash', 'RSD', 0, '2025-07-01', false, 0)
        """,
        i["jar"],
    )
    await conn.execute(
        """
        INSERT INTO money_categories (id, name, direction, archived, sort_order)
        VALUES ($1, 'Workshop', 'income', false, 0),
               ($2, 'Ads', 'expense', false, 0),
               ($3, 'Team payouts (Tijana, Stefan)', 'expense', false, 1)
        """,
        i["workshop"],
        i["ads"],
        i["payouts"],
    )
    await conn.execute(
        """
        INSERT INTO money_entries (id, date, kind, amount, currency, account_id, category_id,
                                   counterparty, needs_invoice)
        VALUES ($1, '2026-11-20', 'income', 4000, 'RSD', $3, $4, 'Ana', false),
               ($2, '2026-11-30', 'expense', 10000, 'RSD', $3, $5, 'Tijana', false)
        """,
        i["paid_line"],
        i["payout_line"],
        i["jar"],
        i["workshop"],
        i["payouts"],
    )
    await conn.execute(
        """
        INSERT INTO studio_bookings (id, session_id, participant_id, status, price, currency,
                                     paid, money_entry_id)
        VALUES ($1, $4, $5, 'attended', 4000, 'RSD', true, $8),
               ($2, $4, $6, 'attended', 4000, 'RSD', true, NULL),
               ($3, $7, $9, 'booked', NULL, 'RSD', false, NULL)
        """,
        i["ana_booking"],
        i["firma_booking"],
        i["marko_booking"],
        i["session"],
        i["ana"],
        i["firma"],
        i["lesson"],
        i["paid_line"],
        i["marko"],
    )


async def check_v1(conn) -> None:
    i = IDS
    clients = {
        r["name"]: r
        for r in await conn.fetch("SELECT name, kind, channel, tags FROM studio_clients")
    }
    assert clients["Firma d.o.o."]["kind"] == "company"
    assert clients["Ana"]["kind"] == "person"
    assert clients["Ana"]["channel"] == "instagram"
    assert clients["Marko"]["channel"] == "recommendation"

    team = await conn.fetch(
        "SELECT t.name FROM studio_session_team st JOIN team_members t "
        "ON t.id = st.team_member_id WHERE st.session_id = $1 ORDER BY t.sort_order",
        i["session"],
    )
    assert [r["name"] for r in team] == ["Milica", "Tijana"]
    assert await conn.fetchval("SELECT count(*) FROM team_members") == 3

    bookings = {
        r["id"]: r
        for r in await conn.fetch(
            "SELECT id, client_id, adults, children, adult_price, total, marked_paid "
            "FROM studio_bookings"
        )
    }
    ana = bookings[i["ana_booking"]]
    assert (ana["client_id"], ana["adults"], ana["children"]) == (i["ana"], 1, 0)
    assert (ana["adult_price"], ana["total"], ana["marked_paid"]) == (4000, 4000, False)
    assert bookings[i["firma_booking"]]["marked_paid"] is True  # paid outside the book
    marko = bookings[i["marko_booking"]]
    assert (marko["total"], marko["marked_paid"]) == (None, False)

    line = await conn.fetchrow(
        "SELECT booking_id, client_id, book FROM money_entries WHERE id = $1", i["paid_line"]
    )
    assert (line["booking_id"], line["client_id"], line["book"]) == (
        i["ana_booking"],
        i["ana"],
        "studio",
    )
    payout = await conn.fetchval(
        "SELECT t.name FROM money_entries e JOIN team_members t ON t.id = e.team_member_id "
        "WHERE e.id = $1",
        i["payout_line"],
    )
    assert payout == "Tijana"

    groups = dict(await conn.fetch("SELECT name, expense_group FROM money_categories"))
    assert groups["Ads"] == "marketing"
    assert groups["Team payouts (Tijana, Stefan)"] == "payouts"
    assert groups["Workshop"] is None
    assert "Taxes & fees" in groups and "Profit split" in groups

    course = await conn.fetchval(
        "SELECT classes_per_block FROM studio_programs WHERE id = $1", i["course"]
    )
    assert course == 4


async def check_first_version(conn) -> None:
    i = IDS
    bookings = {
        r["id"]: r
        for r in await conn.fetch(
            "SELECT id, participant_id, price, paid, money_entry_id FROM studio_bookings"
        )
    }
    ana = bookings[i["ana_booking"]]
    assert (ana["participant_id"], ana["price"], ana["paid"]) == (i["ana"], 4000, True)
    assert ana["money_entry_id"] == i["paid_line"]
    firma = bookings[i["firma_booking"]]
    assert (firma["paid"], firma["money_entry_id"]) == (True, None)
    assert bookings[i["marko_booking"]]["paid"] is False

    tags = await conn.fetchval(
        "SELECT CAST(tags AS TEXT) FROM studio_participants WHERE id = $1", i["firma"]
    )
    assert '"company"' in tags and '"vip"' in tags
    assert (
        await conn.fetchval("SELECT led_by FROM studio_sessions WHERE id = $1", i["session"])
        == "Milica i Tijana"
    )
    assert await conn.fetchval("SELECT count(*) FROM money_entries") == 2
    assert await conn.fetchval("SELECT to_regclass('team_members')") is None


async def test_v1_migrations_keep_the_first_versions_data(database):
    alembic(database, "upgrade", BASE)
    conn = await asyncpg.connect(database)
    try:
        await seed_first_version(conn)
    finally:
        await conn.close()

    alembic(database, "upgrade", "head")
    alembic(database, "check")
    conn = await asyncpg.connect(database)
    try:
        await check_v1(conn)
    finally:
        await conn.close()

    alembic(database, "downgrade", BASE)
    conn = await asyncpg.connect(database)
    try:
        await check_first_version(conn)
    finally:
        await conn.close()

    alembic(database, "upgrade", "head")
    conn = await asyncpg.connect(database)
    try:
        await check_v1(conn)
    finally:
        await conn.close()
