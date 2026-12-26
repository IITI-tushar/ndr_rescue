"""Live intake for the demo tenant: new NDRs in the TMS become conversations.

Two sources feed one queue (``ndrs.contact_state = 'new'``):

* the **poller** walks ``GET /v1/ndr`` from the last page backwards. New events land at the end, so an
  ordinary poll is two calls, not the 40+ pages of the whole list. It is the source of truth.
* the **webhook** is only a hint that makes it faster. It is unsigned and the TMS drops events, so we
  take the AWB from it and read the NDR itself from the TMS.

Only NDRs that failed recently are messaged. Older ones are stored as ``backlog`` for the desk: a
message about a delivery from last week is spam. Everything here runs in one task, at the lowest TMS
priority, and an idle cycle does not touch the database (Neon's free compute only sleeps if left alone).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa

from app import db
from app.crypto import webhook_token
from app.services.conversations import (
    BACKGROUND_DEADLINE_S,
    AlreadyContacted,
    NotFound,
    Services,
    UpstreamUnavailable,
)
from app.timeutil import as_utc, parse_iso
from app.tms import TMSClient, TMSError

log = logging.getLogger("ingest")

PER_PAGE = 50
CONTACT_BATCH = 5  # small, so that newer NDRs are looked for in between (background calls: 20/min, retries included)
MAX_HINTS = 500


def awb_from_webhook(payload: Any) -> str | None:
    """Find the AWB in a webhook body: at the top level or one or two objects down (the shape is undocumented)."""
    level = [payload]
    for _ in range(3):
        for obj in level:
            if isinstance(obj, dict) and isinstance(obj.get("awb"), str):
                return obj["awb"]
        level = [v for obj in level if isinstance(obj, dict) for v in obj.values()]
    return None


class Ingestor:
    def __init__(self, svc: Services, api_key: str):
        self.svc, self.settings = svc, svc.settings
        self._api_key = api_key
        self.tenant_id: str | None = None
        self.wake = asyncio.Event()
        self._hints: set[str] = set()
        self._seen: set[str] | None = None  # NDR ids already stored; loaded once, so idle polls need no database
        self._events: dict[str, dict] = {}  # waiting NDRs as read from the TMS (memory only: they hold raw PII)
        self._last_page = 1
        self._maybe_new = True  # rows may be waiting for a first message
        self._tms_down = False  # first contact failed: wait for the next poll instead of retrying at once
        self._webhook_ok = False

    def hint(self, awb: str | None) -> None:
        """Called by the webhook route. No I/O: the TMS gets its 200 straight away."""
        if awb and len(self._hints) < MAX_HINTS:
            self._hints.add(awb)
        self.wake.set()

    # ------------------------------------------------------------------ loop

    async def run(self) -> None:
        next_poll = 0.0
        while True:
            self.wake.clear()
            try:
                poll = time.monotonic() >= next_poll
                await self.cycle(poll=poll)
                if poll:
                    next_poll = time.monotonic() + self.settings.poll_interval_s
            except Exception as exc:  # TMS or database trouble: keep going, the next poll catches up
                log.warning("intake cycle failed: %s", type(exc).__name__)
                self._tms_down = True
                next_poll = time.monotonic() + self.settings.poll_interval_s
            if self._maybe_new and not self._tms_down:
                await asyncio.sleep(0)
                continue  # more people are waiting
            try:
                await asyncio.wait_for(self.wake.wait(), max(1.0, next_poll - time.monotonic()))
            except TimeoutError:
                pass

    async def cycle(self, *, poll: bool = True) -> None:
        if self.tenant_id is None:
            self.tenant_id = await self.svc.upsert_tenant(self._api_key, name="demo", is_demo=True)
        tms = self.svc.tms(self._api_key, deadline_s=BACKGROUND_DEADLINE_S)
        try:
            if poll and not self._webhook_ok:
                await self._register_webhook(tms)
            await self._take_hints(tms)
            if poll:
                if self._seen is None:
                    await self.contact_new()  # the first poll may be a long backfill: serve who is waiting first
                await self.poll_once(tms)
        finally:
            if self.svc.http is None:
                await tms.aclose()
        if self._maybe_new:
            await self.contact_new()

    async def _register_webhook(self, tms: TMSClient) -> None:
        """Once per URL: the TMS may not deduplicate registrations, so remember what was registered."""
        base = (self.settings.public_base_url or "").rstrip("/")
        if not base.startswith("https://") or not self.settings.app_secret:
            self._webhook_ok = True  # local run, or no secret to protect the URL: polling is enough
            return
        url = f"{base}/api/webhooks/tms/{webhook_token(self.tenant_id)}"
        digest = hashlib.sha256(url.encode()).hexdigest()
        t = db.tenants
        async with self.svc.engine.connect() as conn:
            known = (await conn.execute(sa.select(t.c.webhook_hash).where(t.c.id == self.tenant_id))).scalar()
        if known != digest:
            try:
                await tms.register_webhook(url)
            except TMSError as exc:
                log.warning("webhook registration failed, polling meanwhile: %s", type(exc).__name__)
                return
            async with self.svc.engine.begin() as conn:
                await conn.execute(sa.update(t).where(t.c.id == self.tenant_id).values(webhook_hash=digest))
            log.info("webhook registered")
        self._webhook_ok = True

    # ------------------------------------------------------------------ store

    async def _take_hints(self, tms: TMSClient) -> None:
        while self._hints:
            awb = self._hints.pop()
            try:
                ndr = await tms.get_ndr(awb)
            except TMSError as exc:
                log.info("webhook hint skipped, the poller will find it: %s", type(exc).__name__)
                continue
            if ndr:
                await self.store([ndr], "webhook")

    async def poll_once(self, tms: TMSClient) -> int:
        """Store every NDR we have not seen. Pages are collected first and stored oldest first, so an
        interrupted run never leaves a gap behind a page that looks complete."""
        seen = await self._load_seen()
        page = self._last_page
        body = await tms.list_ndrs(page=page, per_page=PER_PAGE)
        last = max(1, -(-int(body.get("total") or 0) // PER_PAGE))
        if last != page:
            page = last
            body = await tms.list_ndrs(page=page, per_page=PER_PAGE)
        pages: list[list[dict]] = []
        while True:
            data = body.get("data") or []
            pages.append([e for e in data if e.get("ndr_id") not in seen])
            # Stop at a full page with nothing new. A part-filled last page proves nothing: a webhook may have
            # delivered its few events while the ones on the page before were dropped.
            if page == 1 or (not pages[-1] and len(data) >= PER_PAGE):
                break
            page -= 1
            body = await tms.list_ndrs(page=page, per_page=PER_PAGE)
        stored = 0
        for events in reversed(pages):
            stored += await self.store(events, "poll")
        self._last_page = last
        if stored:
            log.info("poll stored %d new NDR(s)", stored)
        return stored

    async def _load_seen(self) -> set[str]:
        if self._seen is None:
            async with self.svc.engine.connect() as conn:
                rows = await conn.execute(sa.select(db.ndrs.c.ndr_id).where(db.ndrs.c.tenant_id == self.tenant_id))
                self._seen = set(rows.scalars())
        return self._seen

    async def store(self, events: list[dict[str, Any]], source: str) -> int:
        """Insert the events we do not have yet, with a timeline entry each. Returns how many were new."""
        seen = await self._load_seen()
        by_id = {e["ndr_id"]: e for e in events if e.get("ndr_id") and e.get("awb") and e["ndr_id"] not in seen}
        if not by_id:
            return 0
        t = db.ndrs
        async with self.svc._upsert_lock, self.svc.engine.begin() as conn:
            existing = set((await conn.execute(sa.select(t.c.ndr_id).where(
                t.c.tenant_id == self.tenant_id, t.c.ndr_id.in_(list(by_id))))).scalars())
            rows = [self.svc.ndr_values(self.tenant_id, e, source, contact_state=self._contact_state(e))
                    for ndr_id, e in by_id.items() if ndr_id not in existing]
            if rows:
                await conn.execute(sa.insert(t), rows)
                now = self.svc.clock()
                await conn.execute(sa.insert(db.events), [dict(
                    tenant_id=self.tenant_id, awb=r["awb"], conversation_id=None, type="NDR_INGESTED",
                    detail={"ndr_id": r["ndr_id"], "reason": r["reason_code"], "source": source,
                            "contact": r["contact_state"]}, created_at=now) for r in rows])
        seen.update(by_id)
        for r in rows:
            if r["contact_state"] == "new":
                self._events[r["awb"]] = by_id[r["ndr_id"]]
                self._maybe_new = True
        return len(rows)

    def _cutoff(self) -> datetime:
        return self.svc.clock() - timedelta(hours=self.settings.contact_max_age_h)

    def _contact_state(self, event: dict[str, Any]) -> str:
        attempted = event.get("attempted_at")
        return "new" if attempted and parse_iso(attempted) >= self._cutoff() else "backlog"

    # ------------------------------------------------------------------ first contact

    async def contact_new(self) -> int:
        """Send the opener to one small batch of waiting NDRs, newest first (still inside the 30-minute goal).

        One batch only: draining a long queue here would keep a brand-new NDR waiting behind old ones.
        """
        t = db.ndrs
        started = 0
        self._tms_down = False
        async with self.svc.engine.connect() as conn:
            rows = (await conn.execute(sa.select(t.c.id, t.c.awb, t.c.source, t.c.attempted_at).where(
                t.c.tenant_id == self.tenant_id, t.c.contact_state == "new")
                .order_by(t.c.attempted_at.desc()).limit(CONTACT_BATCH))).mappings().all()
        self._maybe_new = len(rows) == CONTACT_BATCH
        for row in rows:
            if as_utc(row["attempted_at"]) < self._cutoff():  # it waited too long, e.g. through an outage
                await self._mark(row["id"], "backlog")
                continue
            try:
                await self.svc.start_conversation(self._api_key, row["awb"], channel="chat", source=row["source"],
                                                  suppress_settled=True, first_contact=True,
                                                  ndr=self._events.get(row["awb"]))
                started += 1
            except AlreadyContacted:
                pass
            except NotFound:
                await self._mark(row["id"], "failed")
            except UpstreamUnavailable:
                log.warning("first contact paused: TMS unavailable")
                self._maybe_new = self._tms_down = True  # still 'new', so retry after the next poll or webhook
                break
            self._events.pop(row["awb"], None)
        return started

    async def _mark(self, row_id: int, state: str) -> None:
        t = db.ndrs
        async with self.svc.engine.begin() as conn:
            await conn.execute(sa.update(t).where(t.c.id == row_id, t.c.contact_state == "new")
                               .values(contact_state=state))
