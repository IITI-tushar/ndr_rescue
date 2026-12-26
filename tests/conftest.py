from __future__ import annotations

import asyncio
import os
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.main import create_app
from app.services.ingest import Ingestor
from app.settings import get_settings
from app.tms import RateLimiter, TMSClient
from app.tms.fake import FakeTMSState, create_fake_tms

BASE = "http://fake-tms"
os.environ["SCHEDULER_ENABLED"] = "false"  # tests run intake and timers by hand
os.environ["LLM_PROVIDER"] = "none"  # a real key in .env must never be spent by the tests


class FakeClock:
    """Virtual monotonic clock + wall clock. ``sleep`` advances time instantly and yields."""

    def __init__(self, start: datetime | None = None):
        self.t = 1000.0
        self.start_wall = start or datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # Wed 11:30 IST
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    def now(self) -> datetime:
        return self.start_wall + timedelta(seconds=self.t - 1000.0)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
        await asyncio.sleep(0)


@dataclass
class TMSEnv:
    clock: FakeClock
    state: FakeTMSState
    api_key: str
    limiter: RateLimiter
    transport: httpx.ASGITransport

    def client(self, **kw) -> TMSClient:
        params = dict(
            base_url=BASE, limiter=self.limiter, transport=self.transport,
            sleep=self.clock.sleep, clock=self.clock.monotonic, rng=random.Random(1).random,
        )
        params.update(kw)
        return TMSClient(self.api_key, **params)

    def writes(self, awb: str, event: str) -> list[dict]:
        return self.state.timeline_events(self.api_key, awb, event)

    def statuses(self) -> list[int]:
        return [s for _, _, s in self.state.request_log]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_env(clock: FakeClock):
    def _make(**state_kw) -> TMSEnv:
        state_kw.setdefault("seed_events", 30)
        state = FakeTMSState(clock=clock.monotonic, now=clock.now, **state_kw)
        tenant = state.create_tenant("pytest")
        limiter = RateLimiter(limit=28, clock=clock.monotonic, sleep=clock.sleep)
        transport = httpx.ASGITransport(app=create_fake_tms(state))
        return TMSEnv(clock, state, tenant.api_key, limiter, transport)

    return _make


@pytest.fixture
def env(make_env) -> TMSEnv:
    return make_env()


# --------------------------------------------------------------------------- the whole app, with someone at the desk

START = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # Wed 11:30 IST
PASSWORD = "desk-pässword"


class Desk:
    def __init__(self):
        self.now = START
        self.fake = FakeTMSState(seed_events=0, now=lambda: self.now, seed=5, rate_limit=10**6)
        self.tenant = self.fake.create_tenant("demo")

    def ndr(self, age_min: float = 5, tenant=None, **kw) -> dict:
        kw = {"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en", **kw}
        return self.fake.add_ndr(tenant or self.tenant, attempted_at=self.now - timedelta(minutes=age_min), **kw)

    async def login(self, password: str = PASSWORD) -> httpx.Response:
        return await self.http.post("/console/login", json={"password": password})

    async def list(self, **params) -> dict:
        r = await self.http.get("/api/ops/conversations", params=params)
        assert r.status_code == 200, r.text
        return r.json()

    async def row(self, awb: str) -> dict:
        rows = (await self.list(q=awb))["rows"]
        assert len(rows) == 1
        return rows[0]

    async def detail(self, awb: str, *, tms: bool = True) -> dict:
        path = f"/api/ops/conversations/{(await self.row(awb))['id']}"
        body = (await self.http.get(path)).json()
        if tms:  # the first look only starts the TMS read
            await self.app.state.console.shipments.settle()
            body = (await self.http.get(path)).json()
        return body

    async def talk(self, awb: str, *texts: str) -> list[str]:
        """The customer writes. Returns the bot's answers to the last message."""
        conv_id, answers = (await self.row(awb))["id"], []
        for text in texts:
            answers = await self.svc.handle_message(conv_id, text)
        return answers

    async def post(self, awb: str, what: str, **body) -> httpx.Response:
        return await self.http.post(f"/api/ops/conversations/{(await self.row(awb))['id']}/{what}", json=body)

    async def act(self, awb: str, action: str, **fields) -> str:
        r = await self.post(awb, "actions", action=action, **fields)
        return r.json()["result"] if r.status_code == 200 else f"{r.status_code} {r.json()['detail']['message']}"

    async def taken(self, **kw) -> str:
        """A fresh NDR the bot has written to, taken over by the desk."""
        awb = self.ndr(**kw)["awb"]
        await self.ingestor.cycle()
        assert (await self.post(awb, "case", do="take_over")).status_code == 200
        return awb

    def ship(self, awb: str) -> dict:
        return self.tenant.shipments[awb]

    def booked(self, awb: str) -> list[str]:
        return [e["detail"] for e in self.fake.timeline_events(self.tenant.api_key, awb, "REATTEMPT_SCHEDULED")]

    def shipment_reads(self) -> int:
        n = sum(path.startswith("/v1/shipments/") for _, path, _ in self.fake.request_log)
        self.fake.request_log.clear()
        return n


@pytest.fixture
async def d(monkeypatch, tmp_path):
    for k, v in dict(DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/console.db", DATABASE_URL_UNPOOLED="",
                     TMS_BASE_URL="http://fake-tms", APP_SECRET="test-secret", TMS_CALL_DEADLINE_S="1",
                     TMS_RATE_LIMIT_PER_MIN="100000", PUBLIC_BASE_URL="", OUTBOX_SWEEP_S="0",
                     OPS_PASSWORD=PASSWORD).items():
        monkeypatch.setenv(k, v)
    desk = Desk()
    monkeypatch.setenv("TMS_API_KEY", desk.tenant.api_key)
    get_settings.cache_clear()
    app = create_app(transport=httpx.ASGITransport(app=create_fake_tms(desk.fake)), clock=lambda: desk.now)
    async with app.router.lifespan_context(app):
        desk.app, desk.svc = app, app.state.svc
        desk.ingestor = Ingestor(desk.svc, desk.tenant.api_key)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            desk.http = client
            yield desk
    get_settings.cache_clear()


@pytest.fixture
async def desk(d: Desk):
    assert (await d.login()).status_code == 200
    return d
