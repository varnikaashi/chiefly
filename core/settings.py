"""Environment settings shared by all services.

Values come from environment variables, or from a `.env` file in the repo root
during development (see `.env.example`). Nothing secret is written in code.
Agent behaviour (model, prompt, limits) lives in configs/*.yaml instead; this
file is only for deployment settings such as database URLs.
"""

from datetime import date
from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Deployment settings read from the environment."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:password@localhost:5432/shopassist
    database_url: str

    # Separate database used only by pytest. Tests wipe it, so it must never be
    # the same as database_url.
    test_database_url: str | None = None

    # Development only: pretend "today" is this date so order ages never drift.
    fixed_today: date | None = None

    # Development only: password given to the two seeded staff accounts.
    # If unset, the seed script generates one and prints it once.
    seed_staff_password: SecretStr | None = None

    # --- Business rules enforced by the MCP servers (defaults are the spec's values) ---
    # R7: refunds allowed up to this many days after delivery (30 = still allowed on day 30).
    refund_window_days: int = 30
    # R8: refunds up to and including this amount are automatic; above it needs staff approval.
    auto_refund_limit_inr: int = 5_000

    # --- MCP servers: where each one listens ---
    mcp_host: str = "127.0.0.1"
    orders_mcp_port: int = 8001
    policies_mcp_port: int = 8002
    support_mcp_port: int = 8003


@lru_cache
def get_settings() -> Settings:
    """Load settings once per process."""
    return Settings()  # values come from the environment
