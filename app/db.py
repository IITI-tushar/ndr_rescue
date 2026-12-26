"""Database schema and engine.

SQLAlchemy Core on an async engine: Neon Postgres in production, SQLite (aiosqlite) in tests and
local runs — one ``DATABASE_URL`` switches between them.

Tables
------
tenants        one row per TMS API key we have seen (demo key + keys handed to the eval hooks)
ndrs           NDR events ingested from the TMS (poll, webhook or eval hook); PII encrypted/masked
conversations  one per (NDR, contact attempt): state machine position, language, outcome
messages       every inbound/outbound chat message
events         the per-shipment timeline: everything that happened, in order
tms_writes     outbox of TMS write intents, unique per idempotency key (no double booking)
opt_outs       phone hashes that said STOP (never message again)
llm_calls      every LLM fallback call: tokens, latency, cost (for ₹ per rescued shipment)
"""

from __future__ import annotations

import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.settings import get_settings

log = logging.getLogger("db")

metadata = sa.MetaData()


def _ts(name: str, **kw) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


tenants = sa.Table(
    "tenants", metadata,
    sa.Column("id", sa.String(32), primary_key=True),  # key fingerprint, never the key itself
    sa.Column("name", sa.String(100), nullable=False, server_default="tenant"),
    sa.Column("api_key_enc", sa.Text),  # Fernet-encrypted, so background jobs survive restarts
    sa.Column("is_demo", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("webhook_hash", sa.String(64)),  # hash of the webhook URL already registered with the TMS
    _ts("created_at", nullable=False, server_default=sa.func.now()),
)

ndrs = sa.Table(
    "ndrs", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("tenant_id", sa.String(32), sa.ForeignKey("tenants.id"), nullable=False),
    sa.Column("ndr_id", sa.String(64), nullable=False),
    sa.Column("awb", sa.String(64), nullable=False),
    sa.Column("brand", sa.String(100)),
    sa.Column("reason_code", sa.String(64)),
    sa.Column("courier_remark", sa.String(255)),
    sa.Column("attempt_no", sa.Integer),
    _ts("attempted_at"),
    sa.Column("payment_mode", sa.String(32)),
    sa.Column("cod_amount", sa.Integer),
    sa.Column("customer_name", sa.String(120)),
    sa.Column("phone_enc", sa.Text),
    sa.Column("phone_hash", sa.String(64)),
    sa.Column("phone_masked", sa.String(20)),
    sa.Column("preferred_language", sa.String(16)),
    sa.Column("city", sa.String(64)),
    sa.Column("pincode", sa.String(10)),
    sa.Column("address", sa.JSON),
    sa.Column("items", sa.JSON),
    sa.Column("source", sa.String(16), nullable=False, server_default="poll"),  # poll|webhook|eval|demo
    # new (to be messaged) -> started; backlog = too old to message; failed = gone from the TMS
    sa.Column("contact_state", sa.String(16)),
    _ts("ingested_at", nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("tenant_id", "ndr_id", name="uq_ndrs_tenant_ndr"),
    sa.Index("ix_ndrs_tenant_awb", "tenant_id", "awb"),
)

conversations = sa.Table(
    "conversations", metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("tenant_id", sa.String(32), sa.ForeignKey("tenants.id"), nullable=False),
    sa.Column("ndr_row_id", sa.Integer, sa.ForeignKey("ndrs.id"), nullable=False),
    sa.Column("awb", sa.String(64), nullable=False),
    sa.Column("ndr_id", sa.String(64), nullable=False),
    sa.Column("brand", sa.String(100)),
    sa.Column("reason_code", sa.String(64)),
    sa.Column("channel", sa.String(16), nullable=False, server_default="chat"),  # chat|voice|eval
    sa.Column("chat_token", sa.String(64), unique=True),
    sa.Column("state", sa.String(32), nullable=False, server_default="START"),
    sa.Column("language", sa.String(16)),
    sa.Column("outcome", sa.String(32)),  # reattempt|address_update|prepaid|rto|opt_out|...
    sa.Column("outcome_detail", sa.JSON),
    sa.Column("draft", sa.JSON),  # pending proposal awaiting confirmation
    sa.Column("ctx", sa.JSON),  # the engine context between turns (done actions, pin facts, ...)
    sa.Column("human_takeover", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("assigned_to", sa.String(64)),
    sa.Column("needs_attention", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("attention_reason", sa.String(64)),
    _ts("first_contact_at"),
    _ts("last_customer_at"),
    _ts("last_bot_at"),
    _ts("reminder_sent_at"),
    _ts("handoff_at"),
    _ts("resolved_at"),
    _ts("created_at", nullable=False, server_default=sa.func.now()),
    _ts("updated_at", nullable=False, server_default=sa.func.now()),
    sa.Index("ix_conv_tenant_awb", "tenant_id", "awb"),
    sa.Index("ix_conv_state", "state"),
)

messages = sa.Table(
    "messages", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("conversation_id", sa.String(36), sa.ForeignKey("conversations.id"), nullable=False),
    sa.Column("direction", sa.String(3), nullable=False),  # in|out
    sa.Column("author", sa.String(16), nullable=False),  # customer|bot|human|system
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("language", sa.String(16)),
    sa.Column("meta", sa.JSON),
    _ts("created_at", nullable=False, server_default=sa.func.now()),
    sa.Index("ix_messages_conv", "conversation_id", "id"),
)

events = sa.Table(
    "events", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("tenant_id", sa.String(32), nullable=False),
    sa.Column("awb", sa.String(64), nullable=False),
    sa.Column("conversation_id", sa.String(36)),
    sa.Column("type", sa.String(48), nullable=False),
    sa.Column("detail", sa.JSON),
    _ts("created_at", nullable=False, server_default=sa.func.now()),
    sa.Index("ix_events_tenant_awb", "tenant_id", "awb", "id"),
)

tms_writes = sa.Table(
    "tms_writes", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("tenant_id", sa.String(32), nullable=False),
    sa.Column("awb", sa.String(64), nullable=False),
    sa.Column("ndr_id", sa.String(64)),
    sa.Column("conversation_id", sa.String(36)),
    sa.Column("action", sa.String(32), nullable=False),
    sa.Column("idem_key", sa.String(64), nullable=False),
    sa.Column("payload", sa.JSON, nullable=False),
    # pending -> succeeded | verified | unknown (retried by the sweeper) | rejected (4xx)
    # superseded: the desk replaced it before it was confirmed, so it must never be retried
    sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
    sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Column("last_error", sa.Text),
    sa.Column("response", sa.JSON),
    _ts("created_at", nullable=False, server_default=sa.func.now()),
    _ts("updated_at", nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("tenant_id", "idem_key", name="uq_tms_writes_key"),
    sa.Index("ix_tms_writes_status", "status"),
)

opt_outs = sa.Table(
    "opt_outs", metadata,
    sa.Column("tenant_id", sa.String(32), primary_key=True),
    sa.Column("phone_hash", sa.String(64), primary_key=True),
    sa.Column("awb", sa.String(64)),
    _ts("created_at", nullable=False, server_default=sa.func.now()),
)

llm_calls = sa.Table(
    "llm_calls", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("conversation_id", sa.String(36)),
    sa.Column("provider", sa.String(32)),
    sa.Column("model", sa.String(64)),
    sa.Column("input_tokens", sa.Integer),
    sa.Column("output_tokens", sa.Integer),
    sa.Column("cost_inr", sa.Float),
    sa.Column("latency_ms", sa.Integer),
    sa.Column("ok", sa.Boolean),
    _ts("created_at", nullable=False, server_default=sa.func.now()),
)  # note: no prompt or response text is stored, only usage


# --------------------------------------------------------------------------- engine


def normalize_db_url(url: str) -> tuple[str, dict]:
    """Turn a Neon/libpq style URL into an asyncpg one plus connect_args.

    ``postgresql://u:p@host/db?sslmode=require&channel_binding=require`` becomes
    ``postgresql+asyncpg://u:p@host/db`` with ``{"ssl": "require"}``: asyncpg rejects libpq-only
    query parameters. Pooled (PgBouncer) hosts also get the statement cache disabled.
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    if not url.startswith("postgresql+asyncpg://"):
        return url, {}
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    connect_args: dict = {}
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    if sslmode and sslmode != "disable":
        connect_args["ssl"] = "require"
    if parts.hostname and "-pooler" in parts.hostname:
        connect_args["statement_cache_size"] = 0
    return urlunsplit(parts._replace(query=urlencode(query))), connect_args


def make_engine(url: str | None = None) -> AsyncEngine:
    url, connect_args = normalize_db_url(url or get_settings().effective_database_url)
    if url.startswith("sqlite"):
        return create_async_engine(url, connect_args=connect_args)
    # Neon suspends idle computes and drops their connections: ping before use, recycle often.
    return create_async_engine(
        url, connect_args=connect_args, pool_size=5, max_overflow=5, pool_pre_ping=True, pool_recycle=240
    )


# Columns added after the first deploy. ``create_all`` never alters existing tables, so new columns are
# listed here and added idempotently at startup (no Alembic for a five-day pilot).
ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("conversations", "ctx", "JSON"),
    ("ndrs", "contact_state", "VARCHAR(16)"),
    ("tenants", "webhook_hash", "VARCHAR(64)"),
]


def _add_missing_columns(sync_conn) -> None:
    inspector = sa.inspect(sync_conn)
    for table, column, ddl_type in ADDED_COLUMNS:
        existing = {c["name"] for c in inspector.get_columns(table)}
        if column not in existing:
            sync_conn.execute(sa.text(f'ALTER TABLE {table} ADD COLUMN {column} {ddl_type}'))
            log.info("added column %s.%s", table, column)


async def init_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.run_sync(_add_missing_columns)


async def ping(engine: AsyncEngine) -> bool:
    try:
        async with engine.connect() as conn:
            await conn.execute(sa.text("SELECT 1"))
        return True
    except Exception as exc:  # report, don't crash the health check
        log.warning("database ping failed: %s", type(exc).__name__)
        return False
