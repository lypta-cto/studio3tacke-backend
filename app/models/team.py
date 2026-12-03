"""
Team — the people who run the studio: Milica, Tijana, Stefan.

Profiles, not accounts: only Milica (and Luka as admin) sign in. A team
member is who ran a session (many to many, `studio_session_team`) and who a
payout went to (`money_entries.team_member_id`) — the two things their pay is
worked out from later.

Seeded with the three of them (in the migration for an existing book, on the
first read for a fresh one). Archive, don't delete.
"""

from sqlalchemy import Boolean, Column, ForeignKey, Integer, String, Table
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin

DEFAULT_TEAM = ["Milica", "Tijana", "Stefan"]


class TeamMember(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "team_members"

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # A Tailwind palette name, for their initials on the agenda
    color: Mapped[str | None] = mapped_column(String(30))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


# Who ran a session: one or more of the team. CASCADE with the session; a
# team member who ran sessions is archived (inactive), not deleted.
session_team = Table(
    "studio_session_team",
    Base.metadata,
    Column(
        "session_id",
        ForeignKey("studio_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "team_member_id",
        ForeignKey("team_members.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    ),
)
