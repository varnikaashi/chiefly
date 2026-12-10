"""Environment settings shared by all Chiefly services.

Values come from environment variables, or from a `.env` file in the repo root
during development (see `.env.example`). Nothing secret is written in code.
Agent behaviour (models, prompt version, limits) will live in configs/agent.yaml
instead; this file is only for deployment settings such as database URLs.
"""

from datetime import date
from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Deployment settings read from the environment."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:password@localhost:5432/chiefly
    database_url: str

    # Separate database used only by pytest. Tests wipe it, so it must never be
    # the same as database_url.
    test_database_url: str | None = None

    # Development only: pretend "today" is this date so seeded email ages never drift.
    fixed_today: date | None = None

    # Which mailbox, calendar and task list Chiefly talks to: "fake" uses the
    # fake_* tables in Postgres; "google" (from Milestone 6) uses the real APIs.
    provider_mode: Literal["fake", "google"] = "fake"

    # --- MCP servers: where each one listens (private; never exposed publicly) ---
    mcp_host: str = "127.0.0.1"
    mail_mcp_port: int = 8001
    calendar_mcp_port: int = 8002
    tasks_mcp_port: int = 8003
    people_mcp_port: int = 8004
    social_mcp_port: int = 8005


@lru_cache
def get_settings() -> Settings:
    """Load settings once per process."""
    return Settings()  # values come from the environment
