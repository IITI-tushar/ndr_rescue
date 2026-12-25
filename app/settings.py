"""Runtime configuration, read from the environment (and `.env` locally)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Database. Neon gives both a pooled and a direct URL; a single-process app is happiest on the
    # direct one, so DATABASE_URL_UNPOOLED wins when it is set. Tests and local runs fall back to SQLite.
    database_url: str = Field(default="sqlite+aiosqlite:///./ndr_rescue.db", alias="DATABASE_URL")
    database_url_unpooled: str | None = Field(default=None, alias="DATABASE_URL_UNPOOLED")

    # TMS
    tms_base_url: str = Field(default="https://d2fx6o52qv8n2b.cloudfront.net", alias="TMS_BASE_URL")
    # Key of the tenant the app polls and demos with. Eval hooks bring their own keys.
    demo_tms_api_key: str | None = Field(default=None, alias="TMS_API_KEY")
    tms_rate_limit_per_min: int = Field(default=28, alias="TMS_RATE_LIMIT_PER_MIN")  # sandbox allows 30
    tms_poller_reserve: int = Field(default=8, alias="TMS_POLLER_RESERVE")  # slots the poller may not use
    tms_request_timeout_s: float = Field(default=10.0, alias="TMS_REQUEST_TIMEOUT_S")
    tms_call_deadline_s: float = Field(default=25.0, alias="TMS_CALL_DEADLINE_S")

    # App
    app_secret: str | None = Field(default=None, alias="APP_SECRET")  # Fernet key for stored secrets
    public_base_url: str | None = Field(default=None, alias="PUBLIC_BASE_URL")
    eval_hooks_enabled: bool = Field(default=False, alias="EVAL_HOOKS_ENABLED")
    ops_password: str | None = Field(default=None, alias="OPS_PASSWORD")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # Retry writes whose response was lost (same idempotency key). 0 disables the background loop.
    outbox_sweep_s: float = Field(default=30.0, alias="OUTBOX_SWEEP_S")

    # LLM fallback (optional, classification only, masked input). Off unless explicitly enabled.
    llm_fallback_enabled: bool = Field(default=False, alias="LLM_FALLBACK_ENABLED")
    llm_provider: str = Field(default="none", alias="LLM_PROVIDER")  # none | openai (Groq etc.) | anthropic
    llm_api_key: str | None = Field(default=None, alias="LLM_API_KEY")
    llm_model: str | None = Field(default=None, alias="LLM_MODEL")
    llm_base_url: str | None = Field(default=None, alias="LLM_BASE_URL")
    llm_timeout_s: float = Field(default=3.0, alias="LLM_TIMEOUT_S")
    llm_usd_per_m_in: float = Field(default=0.0, alias="LLM_USD_PER_M_IN")  # 0 on a free tier
    llm_usd_per_m_out: float = Field(default=0.0, alias="LLM_USD_PER_M_OUT")
    inr_per_usd: float = Field(default=85.0, alias="INR_PER_USD")

    @property
    def effective_database_url(self) -> str:
        return self.database_url_unpooled or self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
