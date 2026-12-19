"""Environment settings shared by all Chiefly services.

Values come from environment variables, or from a `.env` file in the repo root
during development (see `.env.example`). Nothing secret is written in code.
Agent behaviour (models, prompt version, limits) will live in configs/agent.yaml
instead; this file is only for deployment settings such as database URLs.
"""

from datetime import date
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Deployment settings read from the environment."""

    # env_ignore_empty: a line like "LLM_MODEL=" in .env means "not set", so defaults apply.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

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

    # --- Guardrail limits (docs/BUILD_PROMPT.md Sections 9 and 10) ---
    # Kept here, not written into the servers, so they can be changed (and tested)
    # without touching code. The defaults are the numbers in the specification.
    mail_days_back_max: int = 30  # rule R12: only the last 30 days of email
    mail_search_results_max: int = 20
    calendar_range_days_max: int = 31
    free_slots_max: int = 5
    emails_per_day_max: int = 20  # rule R7, counted per India-time day
    emails_per_hour_max: int = 5  # rule R7
    approval_expiry_hours: int = 48  # an unanswered approval card expires after this
    send_retries: int = 2  # executor: extra tries when the mail or calendar service fails
    send_retry_seconds: float = 3.0  # wait before each extra try (doubled each time)
    card_sweep_seconds: int = 30  # bot: how often it looks for cards that still need sending

    # --- Embeddings: memories are searched by meaning (Milestone 3) ---
    # "voyage" calls the Voyage AI API; "fake" is an offline stand-in for tests and
    # AgentCI (it matches shared words, not meaning).
    embedding_provider: Literal["voyage", "fake"] = "voyage"
    embedding_api_key: SecretStr | None = None
    embedding_model: str | None = None  # e.g. voyage-4
    # Keys made in MongoDB Atlas ("Model API Keys") use this address; keys made on
    # voyageai.com use https://api.voyageai.com/v1/embeddings instead.
    embedding_url: str = "https://ai.mongodb.com/v1/embeddings"
    embedding_dimensions: int = 1024  # voyage-4 also offers 256, 512 and 2048
    embedding_timeout_seconds: float = 30.0
    # Voyage's free tier allows 3 requests a minute. Chiefly never sends more: when
    # they are used up, memory search is skipped (Chiefly carries on without it).
    embedding_requests_per_minute: int = 3

    # --- Memory ---
    recall_results_max: int = 5
    # How alike (0 to 1) a memory must be to the question to count as relevant.
    # Tuned on voyage-4 (see tests/test_embeddings_live.py): related questions scored
    # 0.27 to 0.66, unrelated ones 0.20 or less.
    recall_min_similarity: float = 0.25
    tasks_list_max: int = 50
    # The same recall question within this many minutes is answered from memory,
    # without asking Voyage again (saving a new memory clears this cache).
    recall_cache_minutes: int = 10

    # --- AI model (Milestone 4). Models, prompt and limits are in configs/agent.yaml ---
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None  # overrides main_model in configs/agent.yaml
    llm_cheap_model: str | None = None  # overrides cheap_model
    agent_config_path: str = "configs/agent.yaml"
    # Model spending limit per India-time day, in rupees (0 on the free tier).
    daily_spend_cap_inr: float = 100.0

    # --- Telegram (Milestone 4) ---
    telegram_bot_token: SecretStr | None = None

    # --- Dashboard (Milestone 6) ---
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    # The address the owner types in the browser. Google sends the owner back to
    # <public_url>/google/callback, so it must match the redirect URI registered in
    # Google Cloud exactly (localhost and 127.0.0.1 count as different addresses).
    public_url: str = "http://localhost:8000"
    # Signs dashboard cookies and form tokens, and keys the login-code hashes.
    session_secret: SecretStr | None = None
    session_hours: int = 24  # a dashboard login lasts this long
    login_code_minutes: int = 10
    login_code_attempts: int = 5  # wrong guesses allowed per code
    login_codes_per_15_minutes: int = 3  # codes that may be requested per address

    # --- Google (Milestone 6) ---
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    # Fernet key that encrypts Google (and later LinkedIn) refresh tokens in the database.
    token_encryption_key: SecretStr | None = None
    # A Google Cloud project in "Testing" status gets refresh tokens that stop working
    # after 7 days, so the dashboard shows that date and Chiefly warns before it.
    google_token_days: int = 7
    google_timeout_seconds: float = 30.0
    google_retries: int = 2  # extra tries (with backoff) when Google is busy or unreachable


@lru_cache
def get_settings() -> Settings:
    """Load settings once per process."""
    return Settings()  # values come from the environment
