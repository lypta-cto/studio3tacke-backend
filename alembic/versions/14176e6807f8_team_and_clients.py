"""team and clients: the team who runs sessions; participants become clients

- `team_members`, seeded with Milica, Tijana and Stefan (when empty), and
  `studio_session_team` — who ran a session. A session's free-text `led_by`
  is read into it: every team member named there is linked ("Tijana",
  "Milica i Tijana", "Stefan, Milica"). `led_by` itself is kept.
- `studio_participants` becomes `studio_clients` (people *and* companies):
  renamed in place, every row kept, plus `kind` (person), `tax_id` and
  `channel` — read from the free-text `source` where it obviously says
  Instagram / website / a friend.
- `studio_bookings.participant_id` becomes `client_id` (the payer).

Revision ID: 14176e6807f8
Revises: c618467a5994
Create Date: 2026-12-03 15:00:00
"""

import re
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "14176e6807f8"
down_revision: str | None = "c618467a5994"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TEAM = ["Milica", "Tijana", "Stefan"]

client_kind = postgresql.ENUM("person", "company", name="studio_client_kind")
channel = postgresql.ENUM(
    "instagram", "website", "recommendation", "walk_in", "other", name="studio_channel"
)

# Free text → channel, for the obvious cases only (Serbian and English)
CHANNEL_WORDS = [
    ("instagram", ("insta", "ig")),
    ("website", ("sajt", "site", "web", "google")),
    ("recommendation", ("prepor", "friend", "drug", "recomm", "referr")),
    ("walk_in", ("walk", "prolaz", "usput")),
]


def _channel_of(source: str) -> str | None:
    text = source.lower()
    words = set(re.findall(r"[a-zšđčćž]+", text))
    for value, needles in CHANNEL_WORDS:
        for needle in needles:
            if needle in words or (len(needle) > 2 and needle in text):
                return value
    return None


def upgrade() -> None:
    bind = op.get_bind()

    # --- Team
    op.create_table(
        "team_members",
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("color", sa.String(length=30), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "studio_session_team",
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("team_member_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["studio_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["team_member_id"], ["team_members.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("session_id", "team_member_id"),
    )
    op.create_index(
        op.f("ix_studio_session_team_team_member_id"),
        "studio_session_team",
        ["team_member_id"],
        unique=False,
    )

    team = sa.table(
        "team_members",
        sa.column("id", sa.Uuid()),
        sa.column("name", sa.String()),
        sa.column("active", sa.Boolean()),
        sa.column("sort_order", sa.Integer()),
    )
    ids = {name: uuid.uuid4() for name in TEAM}
    op.bulk_insert(
        team,
        [
            {"id": ids[name], "name": name, "active": True, "sort_order": order}
            for order, name in enumerate(TEAM)
        ],
    )

    links = []
    for session_id, led_by in bind.execute(
        sa.text("SELECT id, led_by FROM studio_sessions WHERE led_by IS NOT NULL")
    ):
        words = set(re.findall(r"\w+", led_by.lower()))
        for name in TEAM:
            if name.lower() in words:
                links.append({"session_id": session_id, "team_member_id": ids[name]})
    if links:
        op.bulk_insert(
            sa.table(
                "studio_session_team",
                sa.column("session_id", sa.Uuid()),
                sa.column("team_member_id", sa.Uuid()),
            ),
            links,
        )

    # --- Participants → clients, renamed in place so every row and link stays
    op.rename_table("studio_participants", "studio_clients")
    op.execute(
        "ALTER TABLE studio_clients RENAME CONSTRAINT studio_participants_pkey TO studio_clients_pkey"
    )
    op.execute("ALTER INDEX ix_studio_participants_name RENAME TO ix_studio_clients_name")

    client_kind.create(bind, checkfirst=True)
    channel.create(bind, checkfirst=True)
    op.add_column(
        "studio_clients",
        sa.Column(
            "kind",
            postgresql.ENUM(name="studio_client_kind", create_type=False),
            server_default="person",
            nullable=False,
        ),
    )
    op.add_column("studio_clients", sa.Column("tax_id", sa.String(length=20), nullable=True))
    op.add_column(
        "studio_clients",
        sa.Column(
            "channel", postgresql.ENUM(name="studio_channel", create_type=False), nullable=True
        ),
    )
    for client_id, source in bind.execute(
        sa.text("SELECT id, source FROM studio_clients WHERE source IS NOT NULL")
    ):
        value = _channel_of(source)
        if value is not None:
            bind.execute(
                sa.text(
                    "UPDATE studio_clients SET channel = CAST(:v AS studio_channel) WHERE id = :id"
                ),
                {"v": value, "id": client_id},
            )
    # Tagged "company" (the old way of saying it): a company
    bind.execute(
        sa.text(
            "UPDATE studio_clients SET kind = 'company' "
            "WHERE CAST(tags AS TEXT) LIKE '%\"company\"%'"
        )
    )

    # --- The booking's participant is its payer, a client
    op.alter_column("studio_bookings", "participant_id", new_column_name="client_id")
    op.execute(
        "ALTER TABLE studio_bookings RENAME CONSTRAINT studio_bookings_participant_id_fkey "
        "TO studio_bookings_client_id_fkey"
    )
    op.execute(
        "ALTER TABLE studio_bookings RENAME CONSTRAINT uq_studio_booking_participant "
        "TO uq_studio_booking_client"
    )
    op.execute(
        "ALTER INDEX ix_studio_bookings_participant_id RENAME TO ix_studio_bookings_client_id"
    )


def downgrade() -> None:
    bind = op.get_bind()

    op.execute(
        "ALTER INDEX ix_studio_bookings_client_id RENAME TO ix_studio_bookings_participant_id"
    )
    op.execute(
        "ALTER TABLE studio_bookings RENAME CONSTRAINT uq_studio_booking_client "
        "TO uq_studio_booking_participant"
    )
    op.execute(
        "ALTER TABLE studio_bookings RENAME CONSTRAINT studio_bookings_client_id_fkey "
        "TO studio_bookings_participant_id_fkey"
    )
    op.alter_column("studio_bookings", "client_id", new_column_name="participant_id")

    # A company keeps the word in its tags, so the next upgrade finds it again
    for client_id, tags in bind.execute(
        sa.text("SELECT id, tags FROM studio_clients WHERE kind = 'company'")
    ):
        tags = list(tags or [])
        if "company" not in tags:
            bind.execute(
                sa.text("UPDATE studio_clients SET tags = :tags WHERE id = :id").bindparams(
                    sa.bindparam("tags", type_=sa.JSON())
                ),
                {"tags": [*tags, "company"], "id": client_id},
            )
    op.drop_column("studio_clients", "channel")
    op.drop_column("studio_clients", "tax_id")
    op.drop_column("studio_clients", "kind")
    channel.drop(bind, checkfirst=True)
    client_kind.drop(bind, checkfirst=True)
    op.execute("ALTER INDEX ix_studio_clients_name RENAME TO ix_studio_participants_name")
    op.execute(
        "ALTER TABLE studio_clients RENAME CONSTRAINT studio_clients_pkey TO studio_participants_pkey"
    )
    op.rename_table("studio_clients", "studio_participants")

    # Who ran a session goes back into `led_by` where that was empty
    rows = bind.execute(
        sa.text(
            "SELECT st.session_id, tm.name FROM studio_session_team st "
            "JOIN team_members tm ON tm.id = st.team_member_id "
            "JOIN studio_sessions s ON s.id = st.session_id "
            "WHERE s.led_by IS NULL ORDER BY tm.sort_order, tm.name"
        )
    )
    names: dict = {}
    for session_id, name in rows:
        names.setdefault(session_id, []).append(name)
    for session_id, people in names.items():
        bind.execute(
            sa.text("UPDATE studio_sessions SET led_by = :v WHERE id = :id"),
            {"v": ", ".join(people)[:120], "id": session_id},
        )

    op.drop_index(op.f("ix_studio_session_team_team_member_id"), table_name="studio_session_team")
    op.drop_table("studio_session_team")
    op.drop_table("team_members")
