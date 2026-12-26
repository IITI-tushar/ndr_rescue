"""No-reply timers: one reminder, then a handoff to the desk.

Nothing is kept in memory that matters: what is due is computed from the conversation rows, so a
restart loses no timer. The loop sleeps until the next due time, or until a chat changes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import sqlalchemy as sa

from app import db
from app.agent import engine as eng
from app.services.conversations import UNTIMED_CHANNELS, Services

log = logging.getLogger("scheduler")


async def run_due_timers(svc: Services) -> datetime | None:
    """Fire every timer that is due. Returns when the next one is, or None if nobody is being waited for."""
    t = db.conversations
    async with svc.engine.connect() as conn:
        rows = (await conn.execute(sa.select(
            t.c.id, t.c.channel, t.c.human_takeover, t.c.state, t.c.last_bot_at, t.c.last_customer_at, t.c.ctx,
        ).where(t.c.channel.not_in(UNTIMED_CHANNELS), t.c.state.in_((eng.AWAIT_INFO, eng.AWAIT_CONFIRM))))).mappings().all()
    now = svc.clock()
    upcoming: list[datetime] = []
    for row in rows:
        due = svc.timer_due(row)
        if due is None:
            continue
        if due > now:
            upcoming.append(due)
            continue
        try:
            await svc.run_timer(row["id"])  # also signals ``activity``, so a new reminder's handoff gets scheduled
        except Exception as exc:  # one broken conversation must not stop the others
            log.warning("timer failed: %s", type(exc).__name__)
    return min(upcoming, default=None)


async def timers_forever(svc: Services, *, min_sleep_s: float = 1.0) -> None:
    while True:
        svc.activity.clear()
        timeout: float | None = None
        try:
            due = await run_due_timers(svc)
            if due is not None:
                timeout = max(min_sleep_s, (due - svc.clock()).total_seconds())
        except Exception as exc:  # the database may be waking up
            log.warning("timer loop failed: %s", type(exc).__name__)
            timeout = 30.0
        try:
            await asyncio.wait_for(svc.activity.wait(), timeout)
        except TimeoutError:
            pass
