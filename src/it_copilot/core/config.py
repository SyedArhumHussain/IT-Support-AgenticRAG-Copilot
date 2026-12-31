"""Application settings, loaded from the environment (and `.env` in development)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The package is installed in editable mode (src layout), so this resolves to the
# repository root locally and to /app inside the Docker image.
PROJECT_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_DIR = PROJECT_ROOT / "frontend"
DATA_DIR = PROJECT_ROOT / "data"
AUDIT_DB_PATH = DATA_DIR / "audit.db"
SAMPLE_KB_DIR = DATA_DIR / "sample_kb"

# Client timeouts (seconds per attempt) and retry counts.
LLM_TIMEOUT_S = 30.0
LLM_MAX_RETRIES = 2
EMBEDDING_TIMEOUT_S = 15.0
EMBEDDING_MAX_RETRIES = 2
TAVILY_TIMEOUT_S = 10.0
TAVILY_RETRIES = 1
NEON_AUTH_TIMEOUT_S = 10.0
# The Pinecone SDK retries on its own, so we add no retries for it.
PINECONE_QUERY_TIMEOUT_S = 3.0
PINECONE_WRITE_TIMEOUT_S = 10.0  # upsert, list, delete
PINECONE_CONTROL_TIMEOUT_S = 10.0  # describe/create index
PINECONE_INDEX_READY_TIMEOUT_S = 120.0

CHUNK_SIZE = 900
CHUNK_OVERLAP = 120
MIN_ADMIN_KEY_LENGTH = 32

DEFAULT_TICKET_CATEGORIES = [
    "Network / VPN",
    "Account / Login",
    "Hardware",
    "Software / Application",
    "Email / Microsoft 365",
    "Printer",
    "Server / Infrastructure",
    "Security",
    "Access / Permissions",
    "Other",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,  # validation errors must never echo key values
    )

    OPENAI_API_KEY: SecretStr | None = None
    OPENAI_CHAT_MODEL: str = "gpt-4o-mini"
    EMBEDDING_MODEL: str = "text-embedding-3-small"
    EMBEDDING_DIMENSION: int = Field(default=1536, gt=0)
    PINECONE_API_KEY: SecretStr | None = None
    PINECONE_INDEX_NAME: str = "it-copilot-kb"
    PINECONE_NAMESPACE: str = "novaretail"
    PINECONE_CLOUD: str = "aws"
    PINECONE_REGION: str = "us-east-1"
    TAVILY_API_KEY: SecretStr | None = None
    ADMIN_API_KEY: SecretStr | None = None
    APP_ENV: Literal["development", "production"] = "development"
    TOP_K: int = Field(default=4, ge=1, le=20)
    MAX_RETRIES: int = Field(default=1, ge=0, le=5)
    WEB_FALLBACK_ENABLED: bool = True
    MAX_UPLOAD_MB: int = Field(default=10, ge=1, le=100)
    CHAT_RATE_LIMIT_PER_MINUTE: int = Field(default=20, ge=1)
    AUDIT_RETENTION_DAYS: int = Field(default=30, ge=1)
    LOG_LEVEL: str = "INFO"

    # Neon Auth (managed Better Auth). When set, the website needs an account.
    NEON_AUTH_BASE_URL: str = ""

    # --- IT operations (tickets, agent, dashboard). Off until DATABASE_URL is set.
    DATABASE_URL: SecretStr | None = None
    LANGGRAPH_CHECKPOINT_DATABASE_URL: SecretStr | None = None  # defaults to DATABASE_URL
    DATABASE_POOL_SIZE: int = Field(default=5, ge=1, le=50)
    TICKET_CATEGORIES: list[str] = Field(default=DEFAULT_TICKET_CATEGORIES, min_length=1)
    TICKET_RATE_LIMIT_PER_MINUTE: int = Field(default=30, ge=1)
    SESSION_HOURS: int = Field(default=8, ge=1, le=168)

    # Minutes on the clock, 24/7. SLA_Pn_MINUTES is the resolution target.
    SLA_P1_MINUTES: int = Field(default=240, ge=1)
    SLA_P2_MINUTES: int = Field(default=480, ge=1)
    SLA_P3_MINUTES: int = Field(default=4320, ge=1)
    SLA_P4_MINUTES: int = Field(default=14400, ge=1)
    SLA_P1_RESPONSE_MINUTES: int = Field(default=15, ge=1)
    SLA_P2_RESPONSE_MINUTES: int = Field(default=60, ge=1)
    SLA_P3_RESPONSE_MINUTES: int = Field(default=240, ge=1)
    SLA_P4_RESPONSE_MINUTES: int = Field(default=1440, ge=1)
    SLA_AT_RISK_PERCENT: int = Field(default=80, ge=1, le=99)
    SLA_PAUSE_FOR_REQUESTER: bool = True
    SLA_PAUSE_FOR_APPROVAL: bool = False

    SIMULATED_ACTIONS_ENABLED: bool = True
    OPERATIONS_AUTO_START: bool = True  # start the agent when a ticket is created
    OPERATIONS_WORKER_ENABLED: bool = True  # run the worker inside the web process
    OPERATIONS_LEASE_SECONDS: int = Field(default=60, ge=2)
    OPERATIONS_MAX_QUESTIONS: int = Field(default=5, ge=0, le=20)
    OPERATIONS_MAX_PROPOSALS: int = Field(default=3, ge=1, le=10)

    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: SecretStr | None = None
    LANGFUSE_HOST: str = "https://cloud.langfuse.com"

    @model_validator(mode="after")
    def _check_production(self) -> Settings:
        if self.APP_ENV != "production":
            return self
        required = ["OPENAI_API_KEY", "PINECONE_API_KEY", "ADMIN_API_KEY"]
        if self.WEB_FALLBACK_ENABLED:
            required.append("TAVILY_API_KEY")
        missing = [name for name in required if not secret_value(getattr(self, name))]
        if missing:
            raise ValueError(f"APP_ENV=production but these keys are missing: {', '.join(missing)}")
        if len(secret_value(self.ADMIN_API_KEY)) < MIN_ADMIN_KEY_LENGTH:
            raise ValueError(
                f"ADMIN_API_KEY must be at least {MIN_ADMIN_KEY_LENGTH} characters in production"
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def max_upload_bytes(self) -> int:
        return self.MAX_UPLOAD_MB * 1024 * 1024


def secret_value(secret: SecretStr | None) -> str:
    """Return the stripped secret, or "" when it is unset."""
    return secret.get_secret_value().strip() if secret else ""


@lru_cache
def get_settings() -> Settings:
    # Other modules call this as `config.get_settings()` so tests can replace it.
    return Settings()
