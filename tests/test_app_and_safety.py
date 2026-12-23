import logging

from fastapi.testclient import TestClient

from app.db import normalize_db_url
from app.safety import PIIMaskingFilter, mask_phone, mask_text


def test_healthz_reports_db(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/t.db")
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "")  # beat any local .env
    from app.settings import get_settings

    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as client:
        resp = client.get("/healthz")
        live = client.get("/livez")
    get_settings.cache_clear()
    assert resp.status_code == 200 and resp.json() == {"status": "ok", "db": True}
    assert live.status_code == 200 and live.json() == {"status": "ok"}


def test_neon_url_is_normalised_for_asyncpg():
    url, args = normalize_db_url(
        "postgresql://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    )
    assert url == "postgresql+asyncpg://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/neondb"
    assert args == {"ssl": "require", "statement_cache_size": 0}
    url, args = normalize_db_url("postgres://u:p@ep-x.neon.tech/db?sslmode=require")
    assert url.startswith("postgresql+asyncpg://") and args == {"ssl": "require"}
    assert normalize_db_url("sqlite+aiosqlite:///x.db") == ("sqlite+aiosqlite:///x.db", {})


def test_mask_text_removes_phone_email_pincode_and_tokens():
    text = "call +91 98765 43210 or 9167021521, mail a.b@x.in, pin 411021, Bearer abc.def-123"
    masked = mask_text(text)
    for secret in ("98765", "9167021521", "a.b@x.in", "411021", "abc.def-123"):
        assert secret not in masked
    assert mask_text("AWB DLVSAMPLE100000 slot evening") == "AWB DLVSAMPLE100000 slot evening"


def test_mask_phone():
    assert mask_phone("9167021521") == "91••••••21"
    assert mask_phone("+91 91670 21521") == "91••••••21"
    assert mask_phone(None) == ""


def test_logging_filter_masks_formatted_args():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "customer %s at %s", ("9167021521", "400013"), None)
    PIIMaskingFilter().filter(record)
    assert record.getMessage() == "customer <phone> at <pin>"
