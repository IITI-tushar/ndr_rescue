"""Runtime configuration, read from the environment (and `.env` locally)."""

from functools import lru_cache

from pydantic import AliasChoices, Field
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

    # Live intake for the demo tenant: poll + webhook, first contact, reminders. Off by default so that tests and
    # local runs never message anyone by accident.
    scheduler_enabled: bool = Field(default=False, alias="SCHEDULER_ENABLED")
    poll_interval_s: float = Field(default=120.0, alias="POLL_INTERVAL_S")
    contact_max_age_h: float = Field(default=24.0, alias="CONTACT_MAX_AGE_H")  # older NDRs are stored, not messaged
    reminder_after_sec: float = Field(default=900.0, alias="REMINDER_AFTER_SEC")
    handoff_after_sec: float = Field(default=1800.0, alias="HANDOFF_AFTER_SEC")  # after the reminder

    # The one call after an unanswered reminder. In the pilot it rings on the customer's chat page, not on a phone.
    voice_call_enabled: bool = Field(default=True, alias="VOICE_CALL_ENABLED")
    call_ring_sec: float = Field(default=60.0, alias="CALL_RING_SEC")

    # LLM fallback (classification only, masked input). On when a key is set.
    llm_fallback_enabled: bool = Field(default=True, alias="LLM_FALLBACK_ENABLED")
    llm_provider: str = Field(default="groq", alias="LLM_PROVIDER")  # groq | openai (compatible) | anthropic | none
    llm_api_key: str | None = Field(default=None, validation_alias=AliasChoices("LLM_API_KEY", "GROQ_API_KEY"))
    llm_model: str | None = Field(default=None, alias="LLM_MODEL")  # comma-separated: tried in order
    llm_rpm: int = Field(default=10, alias="LLM_RPM")  # Groq free tier, per model
    llm_rpd: int = Field(default=100, alias="LLM_RPD")
    llm_max_calls_per_conversation: int = Field(default=5, alias="LLM_MAX_CALLS_PER_CONVERSATION")
    llm_base_url: str | None = Field(default=None, alias="LLM_BASE_URL")
    llm_timeout_s: float = Field(default=3.0, alias="LLM_TIMEOUT_S")
    llm_usd_per_m_in: float = Field(default=0.0, alias="LLM_USD_PER_M_IN")  # 0 on a free tier
    llm_usd_per_m_out: float = Field(default=0.0, alias="LLM_USD_PER_M_OUT")
    # What one WhatsApp message to an Indian number costs, for the cost per rescue. The pilot's web chat costs nothing.
    whatsapp_inr_per_msg: float = Field(default=0.145, alias="WHATSAPP_INR_PER_MSG")
    inr_per_usd: float = Field(default=85.0, alias="INR_PER_USD")

    @property
    def effective_database_url(self) -> str:
        return self.database_url_unpooled or self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
