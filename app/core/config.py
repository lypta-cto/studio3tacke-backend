import os
import re
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, PostgresDsn, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Every knob the app has. Values come from the environment or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- App -----------------------------------------------------------------
    PROJECT_NAME: str = "Studio 3 tačke API"
    API_V1_PREFIX: str = "/api/v1"

    # Used by `python -m app.cli dev` so the port can't drift from whatever
    # the frontend is configured to call.
    API_HOST: str = "127.0.0.1"
    API_PORT: int = 8006
    ENVIRONMENT: Literal["local", "staging", "production"] = "local"
    DEBUG: bool = False

    # --- Database ------------------------------------------------------------
    # Neon: postgresql+asyncpg://user:pass@ep-xxx.region.aws.neon.tech/dbname
    DATABASE_URL: PostgresDsn

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _normalise_database_url(cls, value: str) -> str:
        """Take a connection string exactly as a provider's dashboard prints it.

        Supabase, Azure and Neon all hand out `postgresql://…?sslmode=require`,
        which is the psycopg spelling. The app is async, and asyncpg wants the
        `+asyncpg` driver and `ssl=`, not `sslmode=`. Pasting the dashboard
        string unedited used to mean a container that boots and dies; now it
        just works.
        """
        if not isinstance(value, str):
            return value

        value = re.sub(r"^postgres(ql)?://", "postgresql+asyncpg://", value, count=1)
        return re.sub(r"(?<=[?&])sslmode=", "ssl=", value)

    # --- Security ------------------------------------------------------------
    # Generate with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    SECRET_KEY: str = Field(min_length=32)
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    ALGORITHM: str = "HS256"

    # --- Cookies -------------------------------------------------------------
    # The refresh token lives in an httpOnly cookie the frontend never reads
    REFRESH_COOKIE_NAME: str = "refresh_token"
    COOKIE_SECURE: bool = False  # must be True in production (HTTPS only)
    COOKIE_SAMESITE: Literal["lax", "strict", "none"] = "lax"
    COOKIE_DOMAIN: str | None = None

    # --- CORS ----------------------------------------------------------------
    FRONTEND_URL: str = "http://localhost:3600"

    # NoDecode stops pydantic-settings from trying to JSON-parse this, so the
    # .env can hold a plain comma-separated list instead of a JSON array.
    CORS_ORIGINS: Annotated[list[str], NoDecode] = ["http://localhost:3600"]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _split_origins(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @property
    def cors_origin_regex(self) -> str | None:
        """Locally the dev server's port moves around, so allow any localhost
        port. Never active outside ENVIRONMENT=local."""
        if self.ENVIRONMENT == "local":
            return r"http://(localhost|127\.0\.0\.1):\d+"
        return None

    # --- Google OAuth --------------------------------------------------------
    # Create at https://console.cloud.google.com/apis/credentials
    # Authorised redirect URI: {BACKEND_URL}/api/v1/auth/google/callback
    GOOGLE_CLIENT_ID: str | None = None
    GOOGLE_CLIENT_SECRET: str | None = None
    BACKEND_URL: str = "http://localhost:8006"

    # Who may get an account CREATED through Google sign-in. Comma-separated
    # emails or whole domains ("ana@gmail.com, @tritacke.com"). Accounts
    # that already exist can always sign in with Google; with this EMPTY,
    # Google never creates a new one — the public door stays shut.
    GOOGLE_ALLOWED_EMAILS: Annotated[list[str], NoDecode] = []

    @field_validator("GOOGLE_ALLOWED_EMAILS", mode="before")
    @classmethod
    def _split_allowed_emails(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            return [entry.strip().lower() for entry in value.split(",") if entry.strip()]
        return [entry.lower() for entry in value]

    def google_email_allowed(self, email: str) -> bool:
        needle = email.lower()
        for entry in self.GOOGLE_ALLOWED_EMAILS:
            if entry.startswith("@"):
                if needle.endswith(entry):
                    return True
            elif needle == entry:
                return True
        return False

    @property
    def google_enabled(self) -> bool:
        return bool(self.GOOGLE_CLIENT_ID and self.GOOGLE_CLIENT_SECRET)

    @property
    def google_redirect_uri(self) -> str:
        return f"{self.BACKEND_URL}{self.API_V1_PREFIX}/auth/google/callback"

    # --- Hosting ------------------------------------------------------------
    # Vercel sets VERCEL=1 in every function. It decides the connection pool
    # (app/core/database.py) and where uploads may be written.
    ON_VERCEL: bool = Field(default_factory=lambda: bool(os.environ.get("VERCEL")))

    # --- Uploads -------------------------------------------------------------
    # Local disk. On Vercel the code directory is read-only and only /tmp is
    # writable — and /tmp is gone with the instance, so an uploaded avatar there
    # does not last. Durable files (avatars now, her documents later) belong in
    # Azure Blob Storage: swap app/services/media.py, the rest of the app only
    # ever sees the returned URL.
    UPLOAD_DIR: str = Field(
        default_factory=lambda: "/tmp/uploads" if os.environ.get("VERCEL") else "uploads"
    )
    UPLOAD_URL_PREFIX: str = "/uploads"
    MAX_AVATAR_BYTES: int = 5 * 1024 * 1024

    # --- Branding -------------------------------------------------------------
    # The name a brand-new installation starts with. After that the workspace
    # row owns it and Settings → Workspace is where it changes.
    WORKSPACE_NAME: str = "Studio 3 tačke"

    # --- Fakturify (her invoices) ---------------------------------------------
    # Milica issues invoices in Fakturify; the app mirrors them read-only
    # (app/services/fakturify.py). All optional: with no key the Invoices
    # page says "not connected" and the endpoints answer 501.
    FAKTURIFY_API_BASE: str = "https://fakturio-api.onrender.com/api/v1/metrics"
    # Fakturify's metrics API has two keys; the weaker "read" key is refused
    # on the per-account routes, so the admin key is the weakest that can
    # read her invoices. It can do far more than that on Fakturify's side —
    # the client here only ever sends GETs to her one account's invoices.
    # Secret: never in the browser, never in git.
    FAKTURIFY_ADMIN_KEY: str | None = None
    # Which Fakturify account is hers: by the PIB on its company profile, or
    # straight by id. The id is better — it skips the discovery call, which
    # lists every Fakturify account.
    FAKTURIFY_ACCOUNT_PIB: str | None = None
    FAKTURIFY_ACCOUNT_ID: str | None = None

    @field_validator(
        "FAKTURIFY_ADMIN_KEY", "FAKTURIFY_ACCOUNT_PIB", "FAKTURIFY_ACCOUNT_ID", mode="before"
    )
    @classmethod
    def _blank_is_unset(cls, value: str | None) -> str | None:
        """`FAKTURIFY_ACCOUNT_ID=` in a .env means not set, not the empty id."""
        if isinstance(value, str):
            return value.strip() or None
        return value

    @property
    def fakturify_configured(self) -> bool:
        return bool(
            self.FAKTURIFY_ADMIN_KEY and (self.FAKTURIFY_ACCOUNT_ID or self.FAKTURIFY_ACCOUNT_PIB)
        )

    # --- Who may join ---------------------------------------------------------
    # This is a private workspace: POST /auth/register is closed, so nobody can
    # sign themselves up. Accounts are made by an admin (POST /users) and
    # claimed on that person's first Google sign-in. Flip this on only if the
    # app ever gets a public side.
    SIGNUP_OPEN: bool = False

    # --- First user ----------------------------------------------------------
    # Seeded by `python -m app.cli seed` so you can sign in immediately
    FIRST_SUPERUSER_EMAIL: str = "admin@example.com"
    FIRST_SUPERUSER_PASSWORD: str = "changeme123"


@lru_cache
def get_settings() -> Settings:
    """Cached so the .env file is read once per process."""
    return Settings()  # type: ignore[call-arg]


settings = get_settings()
