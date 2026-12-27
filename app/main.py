"""FastAPI entry point.

Health checks, DB bootstrap, shared TMS plumbing and the routers. ``create_app`` lets tests and the
offline eval inject a fake TMS transport and a frozen clock.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.agent.llm import from_settings as llm_from_settings
from app.api import chat, ops, webhooks
from app.api import eval as eval_api
from app.db import init_db, make_engine, ping
from app.safety import configure_logging
from app.services.console import Console
from app.services.conversations import Services
from app.services.demo import Demo
from app.services.desk import Desk
from app.services.ingest import Ingestor
from app.services.metrics import Metrics
from app.services.scheduler import timers_forever
from app.services.voice import Voice
from app.settings import get_settings
from app.tms import RateLimiter

log = logging.getLogger("app")


async def _sweep_forever(svc: Services, every_s: float) -> None:
    """Outbox sweeper: re-send writes that are still pending/unknown, always with their original key."""
    while True:
        await asyncio.sleep(every_s)
        if not svc.outbox_dirty:
            continue  # nothing unconfirmed: leave the database alone so that Neon can sleep
        try:
            done = await svc.sweep_outbox(older_than_s=every_s)
            if done:
                log.info("outbox sweeper resolved %d write(s)", done)
        except Exception as exc:  # keep sweeping; the DB may be waking up
            log.warning("outbox sweep failed: %s", type(exc).__name__)


def _make_lifespan(transport: httpx.AsyncBaseTransport | None, clock):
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
        http = None if transport else httpx.AsyncClient(timeout=settings.tms_request_timeout_s)
        app.state.settings = settings
        app.state.engine = engine
        app.state.limiter = limiter
        app.state.http = http
        extra = {"clock": clock} if clock else {}
        app.state.svc = Services(engine=engine, settings=settings, limiter=limiter, http=http,
                                 transport=transport, **extra)
        app.state.svc.llm = llm_from_settings(settings)
        if app.state.svc.llm:
            log.info("LLM fallback on: %r", app.state.svc.llm)
        app.state.console = Console(app.state.svc)
        app.state.metrics = Metrics(app.state.console)
        app.state.demo = Demo(app.state.svc)
        app.state.voice = Voice(app.state.svc)
        app.state.desk = Desk(app.state.svc, app.state.console.shipments)
        app.state.login_guard = ops.LoginGuard()
        app.state.chat_guard = chat.ChatGuard()
        app.state.ingestor = None
        tasks: list[asyncio.Task] = []
        if settings.outbox_sweep_s > 0:
            tasks.append(asyncio.create_task(_sweep_forever(app.state.svc, settings.outbox_sweep_s)))
        if settings.scheduler_enabled:
            tasks.append(asyncio.create_task(timers_forever(app.state.svc)))
            if settings.demo_tms_api_key:
                app.state.ingestor = Ingestor(app.state.svc, settings.demo_tms_api_key)
                tasks.append(asyncio.create_task(app.state.ingestor.run()))
            else:
                log.warning("SCHEDULER_ENABLED without TMS_API_KEY: timers run, intake does not")
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await app.state.demo.aclose()
            await app.state.console.shipments.aclose()
            if app.state.svc.llm:
                await app.state.svc.llm.aclose()
            if http:
                await http.aclose()
            await engine.dispose()

    return lifespan


def _routes(application: FastAPI) -> None:
    @application.get("/livez")
    async def livez() -> dict[str, str]:
        """Process-only liveness. Used by Render's health check and the keep-warm cron.

        Deliberately does not touch the database: Neon's free compute only sleeps if nothing queries it,
        and a ping every few minutes would keep it awake all month and burn the free compute budget.
        """
        return {"status": "ok"}

    @application.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        db_ok = await ping(request.app.state.engine)
        return JSONResponse({"status": "ok" if db_ok else "degraded", "db": db_ok},
                            status_code=200 if db_ok else 503)

    @application.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return (
            "<!doctype html><title>Dellivery NDR Rescue</title>"
            "<h1>Dellivery NDR Rescue</h1><p>Service is running. <a href='/demo'>Demo</a> · "
            "<a href='/console'>Ops console</a> · <a href='/console/metrics'>Metrics</a> · "
            "<a href='/docs'>API docs</a></p>"
        )


def create_app(*, transport: httpx.AsyncBaseTransport | None = None, clock=None) -> FastAPI:
    application = FastAPI(title="Dellivery NDR Rescue", version="0.2.0", lifespan=_make_lifespan(transport, clock))
    application.include_router(eval_api.router)
    application.include_router(webhooks.router)
    application.include_router(ops.pages)
    application.include_router(ops.demo_pages)
    application.include_router(ops.api)
    application.include_router(chat.router)
    application.mount("/static", StaticFiles(directory=ops.WEB / "static"), name="static")
    _routes(application)
    return application


app = create_app()


