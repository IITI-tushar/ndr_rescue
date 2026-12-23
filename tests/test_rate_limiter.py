import asyncio

from app.tms import Priority, RateLimiter


def _limiter(clock, **kw) -> RateLimiter:
    return RateLimiter(limit=kw.pop("limit", 28), clock=clock.monotonic, sleep=clock.sleep, **kw)


async def test_allows_burst_up_to_limit_then_waits_for_window(clock):
    lim = _limiter(clock)
    for _ in range(28):
        assert await lim.acquire("k", Priority.WRITE) == 0
    waited = await lim.acquire("k", Priority.WRITE)
    assert 59.9 <= waited <= 60.1


async def test_priorities_reserve_capacity(clock):
    lim = _limiter(clock, write_reserve=2, poller_reserve=8)
    for _ in range(20):
        await lim.acquire("k", Priority.POLL)
    # Poller is capped at 28 - 8 = 20: it must wait...
    poll = asyncio.create_task(lim.acquire("k", Priority.POLL))
    # ...while reads still get in (cap 26) and writes get the last two (cap 28).
    for _ in range(6):
        assert await lim.acquire("k", Priority.READ) == 0
    for _ in range(2):
        assert await lim.acquire("k", Priority.WRITE) == 0
    assert await poll > 0


async def test_keys_are_independent(clock):
    lim = _limiter(clock, limit=3)
    for _ in range(3):
        await lim.acquire("a", Priority.WRITE)
    assert await lim.acquire("b", Priority.WRITE) == 0


async def test_penalize_blocks_key_until_retry_after(clock):
    lim = _limiter(clock)
    lim.penalize("k", 7)
    waited = await lim.acquire("k", Priority.WRITE)
    assert 6.9 <= waited <= 7.1


async def test_never_exceeds_limit_in_any_window_under_concurrency(clock):
    lim = _limiter(clock, limit=28)
    granted: list[float] = []

    async def worker(priority: Priority):
        for _ in range(10):
            await lim.acquire("k", priority)
            granted.append(clock.monotonic())

    await asyncio.gather(*(worker(p) for p in (Priority.WRITE, Priority.READ, Priority.POLL) * 4))
    assert len(granted) == 120
    granted.sort()
    for i, t in enumerate(granted):
        in_window = [g for g in granted[i:] if g < t + 60.0]
        assert len(in_window) <= 28
