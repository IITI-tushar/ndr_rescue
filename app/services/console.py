"""Read side of the ops console: the shipment list, its filters, and one shipment with chat and timeline.

A row is an NDR, joined to its conversation if it has one, so the backlog (stored, never messaged) is on
the same list as live chats. Every list is scoped to one tenant: chats started by the eval hooks belong to
other API keys and never mix with the live ones.

Nothing here returns ``phone_enc``, and phone numbers a customer typed are masked. What the desk can do is in
``app.services.desk``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa

from app import db
from app.agent import engine as eng
from app.brands import rules_for
from app.safety import mask_phones
from app.services.conversations import TEST_CHANNELS, NotFound, Services
from app.services.demo import DEMO, SIM
from app.timeutil import as_utc, iso_utc, parse_iso
from app.tms.client import Priority, TMSClientError, key_fingerprint

log = logging.getLogger("console")

ATTENTION = "attention"  # a filter across states: a person has to look
CONTACT_STATES = ("new", "backlog", "failed")  # NDRs without a conversation
STATES = (ATTENTION, eng.AWAIT_INFO, eng.AWAIT_CONFIRM, eng.HANDOFF, eng.HUMAN, eng.RESOLVED, eng.CLOSED,
          eng.OPTED_OUT, eng.SUPPRESSED, *CONTACT_STATES)
PREVIEW_CHARS = 120
MARKS = {"eval": "test", "demo": "demo", "sim": "simulated"}

N, C = db.ndrs, db.conversations
_STATE = sa.case((C.c.id.is_(None), sa.func.coalesce(N.c.contact_state, "backlog")), else_=C.c.state)
LANGUAGE = sa.func.coalesce(C.c.language, N.c.preferred_language)
_ATTENTION = sa.case((sa.or_(C.c.needs_attention, C.c.state.in_((eng.HANDOFF, eng.HUMAN))), 1), else_=0)
_CHANGED = sa.func.coalesce(C.c.updated_at, N.c.attempted_at, N.c.ingested_at)
ROWS = N.outerjoin(C, C.c.ndr_row_id == N.c.id)
# STOP on one shipment silences that phone everywhere, except in test chats (see ``TEST_CHANNELS``).
OPTED_OUT = sa.or_(sa.func.coalesce(C.c.state, "") == eng.OPTED_OUT, sa.and_(
    sa.func.coalesce(C.c.channel, "chat").not_in(TEST_CHANNELS), sa.exists().where(
        db.opt_outs.c.tenant_id == N.c.tenant_id, db.opt_outs.c.phone_hash == N.c.phone_hash).correlate(N)))
FILTERS = {"reason": N.c.reason_code, "brand": N.c.brand, "language": LANGUAGE, "outcome": C.c.outcome}


def row_filter(row_id: str):
    """``row_id`` is a conversation id, or ``ndr-<n>`` for an NDR nobody has messaged."""
    ndr_row = re.fullmatch(r"ndr-([0-9]{1,9})", row_id)
    return N.c.id == int(ndr_row[1]) if ndr_row else C.c.id == row_id


def _iso(value: datetime | None) -> str | None:
    return iso_utc(as_utc(value)) if value is not None else None


@dataclass
class _Entry:
    at: datetime  # when the fetch started
    shipment: dict[str, Any] | None
    failed: bool = False


class Shipments:
    """The TMS view of a shipment, cached for a minute.

    The console never waits for the TMS: a miss starts a background read at the lowest priority (customers'
    calls go first) and the next refresh of the page picks up the result.
    """

    TTL = timedelta(seconds=60)
    RETRY = timedelta(seconds=15)  # after a failed read
    MAX_ENTRIES = 300
    MAX_RUNNING = 4  # someone clicking through the list must not queue up a minute of TMS calls

    def __init__(self, svc: Services):
        self.svc = svc
        self._entries: OrderedDict[tuple[str, str], _Entry] = OrderedDict()
        self._tasks: dict[tuple[str, str], asyncio.Task] = {}

    def get(self, tenant_id: str, awb: str, changed_at: datetime | None) -> tuple[dict[str, Any] | None, dict]:
        """Returns (shipment or None, status). ``changed_at``: our last write; an older copy is out of date."""
        key = (tenant_id, awb)
        entry, now = self._entries.get(key), self.svc.clock()
        fresh = entry is not None and now - entry.at < (self.RETRY if entry.failed else self.TTL) and (
            changed_at is None or entry.at >= changed_at)
        if not fresh and key not in self._tasks and len(self._tasks) < self.MAX_RUNNING:
            task = self._tasks[key] = asyncio.create_task(self._fetch(key))
            task.add_done_callback(lambda _: self._tasks.pop(key, None))
        shipment = entry.shipment if entry else None
        state = "ok" if fresh and not entry.failed else "unavailable" if entry and entry.failed else "loading"
        return shipment, {"state": state, "at": _iso(entry.at) if entry and shipment else None}

    def cached(self, tenant_id: str, awb: str) -> dict[str, Any] | None:
        entry = self._entries.get((tenant_id, awb))
        return entry.shipment if entry else None

    async def _fetch(self, key: tuple[str, str]) -> None:
        tenant_id, awb = key
        started, old = self.svc.clock(), self._entries.get(key)
        try:
            tms = self.svc.tms(await self.svc._api_key(tenant_id))
            try:
                entry = _Entry(started, await tms.get_shipment(awb, priority=Priority.POLL))
            finally:
                if self.svc.http is None:
                    await tms.aclose()
        except Exception as exc:  # the console still works from our own data
            log.info("shipment read failed: %s", type(exc).__name__)
            gone = isinstance(exc, TMSClientError)  # e.g. 404: an old copy would be misleading
            entry = _Entry(started, None if gone or old is None else old.shipment, failed=True)
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > self.MAX_ENTRIES:
            self._entries.popitem(last=False)

    async def settle(self) -> None:
        """Wait for the reads that are running (tests)."""
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def aclose(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        await self.settle()


class Console:
    def __init__(self, svc: Services):
        self.svc = svc
        self.shipments = Shipments(svc)
        key = svc.settings.demo_tms_api_key
        self.live_id = key_fingerprint(key) if key else None

    # ------------------------------------------------------------------ list

    async def tenant(self, conn, tenant_id: str | None) -> str | None:
        """The tenant asked for, else the live one, else the one seen last."""
        if tenant_id:
            return tenant_id
        t = db.tenants
        return (await conn.execute(sa.select(t.c.id).order_by(
            sa.case((t.c.id == (self.live_id or ""), 0), else_=1), t.c.created_at.desc()).limit(1))).scalar()

    async def filters(self, tenant_id: str | None = None) -> dict[str, Any]:
        """What the filter boxes offer."""
        t = db.tenants
        async with self.svc.engine.connect() as conn:
            tenant_id = await self.tenant(conn, tenant_id)
            tenants = (await conn.execute(sa.select(t.c.id, t.c.name).order_by(t.c.created_at))).all()
            options = {}
            for name, column in FILTERS.items():
                rows = await conn.execute(sa.select(column).select_from(ROWS).where(
                    N.c.tenant_id == tenant_id, column.is_not(None)).distinct())
                options[name] = sorted(rows.scalars())
        return {"tenant": tenant_id, **options, "tenants": [
            {"id": tid, "label": self._label(tid, name or "key")} for tid, name in tenants]}

    def _label(self, tenant_id: str, name: str) -> str:
        if tenant_id == self.live_id:
            return "Live shipments"
        return name.capitalize() if name in (DEMO, SIM) else f"{name.capitalize()} key {tenant_id[:6]}"

    async def list_rows(self, *, tenant_id: str | None = None, state: str | None = None, q: str | None = None,
                        page: int = 1, per_page: int = 50, **filters: str | None) -> dict[str, Any]:
        """One page, those that need a person first, plus a count per state for the same other filters."""
        m = db.messages
        last_message = sa.select(m.c.text).where(m.c.conversation_id == C.c.id).order_by(
            m.c.id.desc()).limit(1).scalar_subquery()
        async with self.svc.engine.connect() as conn:
            where = [N.c.tenant_id == await self.tenant(conn, tenant_id)]
            where += [FILTERS[name] == value for name, value in filters.items() if value]
            if q and q.strip():
                where.append(N.c.awb.icontains(q.strip(), autoescape=True))
            g = sa.select(_STATE.label("state"), _ATTENTION.label("attention")).select_from(ROWS).where(*where).subquery()
            counts = (await conn.execute(sa.select(g.c.state, g.c.attention, sa.func.count()).group_by(
                g.c.state, g.c.attention))).all()
            if state == ATTENTION:
                where.append(_ATTENTION == 1)
            elif state:
                where.append(_STATE == state)
            rows = (await conn.execute(sa.select(
                N.c.id.label("ndr_row_id"), C.c.id.label("conv_id"), N.c.awb, N.c.brand, N.c.reason_code,
                N.c.customer_name, N.c.city, N.c.attempt_no, _STATE.label("state"), LANGUAGE.label("language"),
                C.c.outcome, _ATTENTION.label("attention"), C.c.attention_reason, C.c.channel,
                _CHANGED.label("changed_at"), last_message.label("last_message"),
            ).select_from(ROWS).where(*where).order_by(
                _ATTENTION.desc(), sa.case((C.c.id.is_(None), 1), else_=0), _CHANGED.desc(), N.c.id.desc(), C.c.id,
            ).limit(per_page).offset((page - 1) * per_page))).mappings().all()

        by_state = dict.fromkeys(STATES, 0)
        for name, attention, n in counts:
            by_state[name] = by_state.get(name, 0) + n
            by_state[ATTENTION] += n if attention else 0
        everything = sum(n for *_, n in counts)
        return {
            "total": by_state.get(state, 0) if state else everything, "all": everything, "counts": by_state,
            "page": page, "per_page": per_page,
            "rows": [{
                "id": r["conv_id"] or f"ndr-{r['ndr_row_id']}", "awb": r["awb"], "brand": r["brand"],
                "reason": r["reason_code"], "customer": r["customer_name"], "city": r["city"],
                "attempt_no": r["attempt_no"], "state": r["state"], "language": r["language"], "outcome": r["outcome"],
                "attention": bool(r["attention"]), "attention_reason": r["attention_reason"],
                "mark": MARKS.get(r["channel"]), "changed_at": _iso(r["changed_at"]),
                "last_message": mask_phones(r["last_message"] or "")[:PREVIEW_CHARS],
            } for r in rows],
        }

    # ------------------------------------------------------------------ one shipment

    async def detail(self, row_id: str) -> dict[str, Any]:
        """If an ``ndr-<n>`` row was messaged since, the answer is that conversation (with its own id)."""
        m = db.messages
        async with self.svc.engine.connect() as conn:
            r = (await conn.execute(sa.select(
                N.c.id.label("ndr_row_id"), N.c.tenant_id, N.c.awb, N.c.ndr_id, N.c.brand, N.c.reason_code,
                N.c.courier_remark, N.c.attempt_no, N.c.attempted_at, N.c.payment_mode, N.c.cod_amount,
                N.c.customer_name, N.c.phone_masked, N.c.address, N.c["items"].label("goods"), C.c.id.label("conv_id"),
                C.c.channel, C.c.outcome, C.c.attention_reason, C.c.first_contact_at, C.c.reminder_sent_at,
                C.c.handoff_at, C.c.resolved_at, _STATE.label("state"), LANGUAGE.label("language"),
                _ATTENTION.label("attention"), C.c.human_takeover, C.c.chat_token, OPTED_OUT.label("opted_out"),
            ).select_from(ROWS).where(row_filter(row_id)).order_by(C.c.created_at.desc()).limit(1))).mappings().first()
            if r is None:
                raise NotFound("no such shipment")
            messages = (await conn.execute(sa.select(m).where(m.c.conversation_id == r["conv_id"]).order_by(
                m.c.id))).mappings().all() if r["conv_id"] else []
        events = await self.svc.timeline(r["tenant_id"], r["awb"])
        writes = [e["at"] for e in events if e["type"] in ("TMS_WRITE_OK", "TMS_WRITE_VERIFIED")]
        ship, tms = self.shipments.get(r["tenant_id"], r["awb"], parse_iso(writes[-1]) if writes else None)
        ship = ship or {}
        body = mask_phones({
            "id": r["conv_id"] or f"ndr-{r['ndr_row_id']}", "contacted": r["conv_id"] is not None,
            "state": r["state"], "language": r["language"], "outcome": r["outcome"],
            "attention": bool(r["attention"]), "attention_reason": r["attention_reason"], "mark": MARKS.get(r["channel"]),
            "human": bool(r["human_takeover"]), "opted_out": bool(r["opted_out"] or ship.get("opted_out")),
            "first_contact_at": _iso(r["first_contact_at"]), "reminder_sent_at": _iso(r["reminder_sent_at"]),
            "handoff_at": _iso(r["handoff_at"]), "resolved_at": _iso(r["resolved_at"]),
            "shipment": {
                "awb": r["awb"], "ndr_id": r["ndr_id"], "brand": r["brand"], "brand_rules": rules_for(r["brand"]).describe(),
                "reason": r["reason_code"], "courier_remark": r["courier_remark"], "attempt_no": r["attempt_no"],
                "attempted_at": _iso(r["attempted_at"]), "customer": r["customer_name"], "phone": r["phone_masked"],
                "cod_amount": r["cod_amount"],
                "items": [{"name": i.get("name"), "qty": i.get("qty")} for i in r["goods"] or [] if isinstance(i, dict)],
                "address": ship.get("address") or r["address"] or {},
                "payment_mode": ship.get("payment_mode") or r["payment_mode"],
                "status": ship.get("status"), "next_attempt": ship.get("next_attempt"),
                "payment_link": ship.get("payment_link"), "opted_out": ship.get("opted_out"),
            },
            "tms": tms,
            "messages": [{"id": x["id"], "from": x["author"], "text": x["text"], "at": _iso(x["created_at"])}
                         for x in messages],
            "timeline": _merge(events, ship.get("timeline") or []),
        })
        # The only way to reach the customer's page: there is no real WhatsApp to deliver the link in the pilot.
        body["chat_url"] = f"/chat/{r['chat_token']}" if r["chat_token"] else None
        return body


def _merge(ours: list[dict[str, Any]], tms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Both timelines in time order. Ties keep each side's own order."""
    merged = []
    for e in tms:
        try:
            at = as_utc(parse_iso(e["at"]))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        merged.append((at, {"at": iso_utc(at), "source": "tms", "type": e.get("event") or "EVENT",
                            "detail": {"text": e["detail"]} if e.get("detail") else {}}))
    merged += [(parse_iso(e["at"]), {"at": e["at"], "source": "agent", "type": e["type"],
                                     "detail": e["detail"] or {}}) for e in ours]
    return [e for _, e in sorted(merged, key=lambda pair: pair[0])]
