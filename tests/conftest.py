from __future__ import annotations

import asyncio
import os
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import pytest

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
