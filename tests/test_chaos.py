"""Chaos: a flaky TMS that drops responses must never cause a double booking.

50 shipments, 30% random 500s, 30% of successful writes "lose" their response, every intent
submitted twice (duplicate click / redelivered message), failures retried by a sweeper pass.
Invariant: each shipment ends with exactly one REATTEMPT_SCHEDULED in its TMS timeline.
"""

import asyncio
from datetime import timedelta

from app.tms import TMSWriteUnknown


async def test_flaky_tms_never_double_books(make_env):
    env = make_env(seed_events=50, error_rate=0.3, lose_write_rate=0.3, seed=42)
    awbs = [e["awb"] for e in env.state.tenant_for(env.api_key).events]
    day = env.state.ist_today() + timedelta(days=2)
    if day.weekday() == 6:
        day += timedelta(days=1)
    slots = ["morning", "afternoon", "evening"]

    async with env.client() as c:
        async def book(i: int, awb: str) -> bool:
            try:
                await c.schedule_reattempt(awb, date=day.isoformat(), slot=slots[i % 3], note=f"conv {i}",
                                           scope=f"NDR-{i}")
                return True
            except TMSWriteUnknown:
                return False

        jobs = [book(i, awb) for i, awb in enumerate(awbs)] * 2  # every intent submitted twice
        results = await asyncio.gather(*jobs)
        pending = {awbs[i % len(awbs)] for i, ok in enumerate(results) if not ok}

        # Sweeper: keep retrying unresolved intents with the same intent (=> same key).
        env.state.error_rate = 0.1
        for _ in range(5):
            if not pending:
                break
            todo = sorted(pending)
            retry = await asyncio.gather(*(book(awbs.index(a), a) for a in todo))
            pending = {a for a, ok in zip(todo, retry, strict=True) if not ok}

    for i, awb in enumerate(awbs):
        booked = env.writes(awb, "REATTEMPT_SCHEDULED")
        assert len(booked) == 1, f"{awb} booked {len(booked)} times"
        ship = env.state.tenant_for(env.api_key).shipments[awb]
        assert ship["next_attempt"] == {"date": day.isoformat(), "slot": slots[i % 3]}
    assert 500 in env.statuses()  # the chaos actually happened
