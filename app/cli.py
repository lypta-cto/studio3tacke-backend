"""
Small maintenance commands.

    python -m app.cli dev              # run the API on the port the frontend expects
    python -m app.cli seed             # create the first owner account
    python -m app.cli secret           # print a SECRET_KEY you can paste into .env
    python -m app.cli invite EMAIL [ROLE]   # make an account for someone to claim with Google
"""

import asyncio
import secrets
import sys

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.models.user import Role
from app.services import auth as auth_service


async def seed() -> None:
    async with SessionLocal() as session:
        existing = await auth_service.get_user_by_email(session, settings.FIRST_SUPERUSER_EMAIL)

        if existing is not None:
            print(f"✓ {existing.email} already exists ({existing.role.value})")
            return

        user = await auth_service.create_user(
            session,
            email=settings.FIRST_SUPERUSER_EMAIL,
            password=settings.FIRST_SUPERUSER_PASSWORD,
            full_name="Owner",
            role=Role.OWNER,
            is_verified=True,
        )
        await session.commit()

        print(f"✓ Created {user.email} with the owner role")
        print(f"  Password: {settings.FIRST_SUPERUSER_PASSWORD}  (change it after signing in)")

    await engine.dispose()


async def invite(email: str, role_name: str = "owner") -> None:
    """Create an account with no password, for someone who signs in with Google.

    `hashed_password` stays null, so there is no password to guess and none to
    send: the account sits there until that person signs in with Google, and
    the callback links the two by email. Run it again to change the role of an
    account that already exists.
    """
    try:
        role = Role(role_name.lower())
    except ValueError:
        print(f"✗ Unknown role {role_name!r}. One of: {', '.join(r.value for r in Role)}")
        raise SystemExit(1) from None

    async with SessionLocal() as session:
        existing = await auth_service.get_user_by_email(session, email)

        if existing is not None:
            if existing.role is role:
                print(f"✓ {existing.email} already exists ({existing.role.value})")
            else:
                was = existing.role.value
                existing.role = role
                await session.commit()
                print(f"✓ {existing.email}: {was} → {role.value}")
        else:
            user = await auth_service.create_user(
                session,
                email=email,
                role=role,
                is_verified=True,
            )
            await session.commit()
            print(f"✓ Created {user.email} ({user.role.value}), no password")
            print("  They sign in with Google; the account links itself by email.")

    await engine.dispose()


def dev() -> None:
    """Reads the port from settings, so plain `uvicorn app.main:app` can't
    silently start on 8000 and leave the frontend talking to nothing."""
    import uvicorn

    print(f"→ http://{settings.API_HOST}:{settings.API_PORT}  (docs at /docs)")
    uvicorn.run(
        "app.main:app",
        host=settings.API_HOST,
        port=settings.API_PORT,
        reload=True,
    )


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else ""

    if command == "dev":
        dev()
    elif command == "seed":
        asyncio.run(seed())
    elif command == "invite":
        if len(sys.argv) < 3:
            print("Usage: python -m app.cli invite EMAIL [ROLE]")
            return 1
        asyncio.run(invite(*sys.argv[2:4]))
    elif command == "secret":
        print(secrets.token_urlsafe(48))
    else:
        print(__doc__)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
