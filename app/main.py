"""FastAPI entry point.

Day 1: health check, DB bootstrap, shared TMS plumbing. Eval hooks, chat, console and the agent
are mounted here as they land.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from app.db import init_db, make_engine, ping
from app.safety import configure_logging
from app.settings import get_settings
from app.tms import RateLimiter, TMSClient

log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = make_engine()
    try:
        await init_db(engine)
    except Exception as exc:  # stay up so /healthz can report it; the DB may just be waking up
        log.error("database init failed: %s", type(exc).__name__)
    # One limiter and one HTTP connection pool for every tenant the app talks to.
    limiter = RateLimiter(
        limit=settings.tms_rate_limit_per_min, poller_reserve=settings.tms_poller_reserve
    )
    http = httpx.AsyncClient(timeout=settings.tms_request_timeout_s)
    app.state.engine = engine
    app.state.limiter = limiter
    app.state.http = http
    try:
        yield
    finally:
        await http.aclose()
        await engine.dispose()


def tms_client_for(app: FastAPI, api_key: str) -> TMSClient:
    settings = get_settings()
    return TMSClient(
        api_key,
        base_url=settings.tms_base_url,
        limiter=app.state.limiter,
        http=app.state.http,
        timeout_s=settings.tms_request_timeout_s,
        deadline_s=settings.tms_call_deadline_s,
    )


app = FastAPI(title="Dellivery NDR Rescue", version="0.1.0", lifespan=lifespan)


@app.get("/livez")
async def livez() -> dict[str, str]:
    """Process-only liveness. Used by Render's health check and the keep-warm cron.

    Deliberately does not touch the database: Neon's free compute only sleeps if nothing queries it,
    and a ping every few minutes would keep it awake all month and burn the free compute budget.
    """
    return {"status": "ok"}


@app.get("/healthz")
async def healthz() -> JSONResponse:
    db_ok = await ping(app.state.engine)
    return JSONResponse({"status": "ok" if db_ok else "degraded", "db": db_ok},
                        status_code=200 if db_ok else 503)


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return (
        "<!doctype html><title>Dellivery NDR Rescue</title>"
        "<h1>Dellivery NDR Rescue</h1><p>Service is running. API docs: <a href='/docs'>/docs</a></p>"
    )
