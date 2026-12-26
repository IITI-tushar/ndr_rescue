"""The numbers on the metrics page, for one account, a period and the same filters as the list.

Everything is counted per failed delivery (NDR), not per chat, and "rescued" is read from confirmed TMS writes, not
from ``conversations.outcome``, which only holds the latest action (a STOP after a booking does not undo it).

contacted   a first message went out                       replied   the customer wrote back
rescued     a new slot, a new address or a payment link is confirmed, and no return was confirmed after it
resolved    rescued, returned, opted out or closed         period    the day the delivery failed, in IST

The rows of one account are added up here rather than in SQL: a median has no portable SQL, and a pilot has a few
thousand rows.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

import sqlalchemy as sa

from app import db
from app.agent import engine as eng
from app.services.console import FILTERS, LANGUAGE, ROWS, Console
from app.timeutil import IST, as_utc

N, C, W, M, L = db.ndrs, db.conversations, db.tms_writes, db.messages, db.llm_calls
CONFIRMED = ("succeeded", "verified")
RESCUES = ("reattempt", "address", "prepaid")
CONTACT_GOAL = timedelta(minutes=30)
_FAILED_AT = sa.func.coalesce(N.c.attempted_at, N.c.ingested_at)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=IST).astimezone(UTC)


def _first(values) -> datetime | None:
    return min((as_utc(v) for v in values if v is not None), default=None)


def ending(states: list[str], attention: bool, writes: list[str]) -> str:
    """Where one contacted delivery stands. ``states``: newest chat first. ``writes``: confirmed ones, oldest first."""
    moves = [w for w in writes if w in ("reattempt", "rto")]
    if moves and moves[-1] == "rto":
        return "returned"
    if any(w in RESCUES for w in writes):
        return "rescued"
    if eng.OPTED_OUT in states:
        return "opted_out"
    if attention and states[0] != eng.CLOSED or states[0] in (eng.HANDOFF, eng.HUMAN):
        return "with_desk"
    return "closed" if states[0] in (eng.CLOSED, eng.RESOLVED) else "open"


RESOLVED = ("rescued", "returned", "opted_out", "closed")
ENDINGS = (*RESOLVED, "with_desk", "open")


class Metrics:
    def __init__(self, console: Console):
        self.console, self.svc = console, console.svc

    async def read(self, *, tenant_id: str | None = None, since: date | None = None, until: date | None = None,
                   **filters: str | None) -> dict[str, Any]:
        """``since`` and ``until`` are IST days, both included."""
        async with self.svc.engine.connect() as conn:
            tenant_id = await self.console.tenant(conn, tenant_id)
            where = [N.c.tenant_id == tenant_id]
            if tenant_id == self.console.live_id:  # our own test runs on the live key are not customers
                where.append(sa.func.coalesce(C.c.channel, N.c.source) != "eval")
            where += [FILTERS[name] == value for name, value in filters.items() if value]
            if since:
                where.append(_FAILED_AT >= _midnight(since))
            if until:
                where.append(_FAILED_AT < _midnight(until + timedelta(days=1)))
            rows = (await conn.execute(sa.select(
                N.c.ndr_id, N.c.reason_code, N.c.brand, LANGUAGE.label("language"), _FAILED_AT.label("failed_at"),
                C.c.id.label("conv_id"), C.c.state, C.c.needs_attention, C.c.first_contact_at, C.c.last_customer_at,
                C.c.reminder_sent_at, C.c.handoff_at, C.c.resolved_at,
            ).select_from(ROWS).where(*where).order_by(C.c.created_at.desc()))).mappings().all()
            writes = (await conn.execute(sa.select(W.c.ndr_id, W.c.action, W.c.status, W.c.attempts).where(
                W.c.tenant_id == tenant_id).order_by(W.c.id))).mappings().all()
            in_account = sa.select(C.c.id).where(C.c.tenant_id == tenant_id)
            messages = (await conn.execute(sa.select(M.c.conversation_id, M.c.direction, sa.func.count()).where(
                M.c.conversation_id.in_(in_account)).group_by(M.c.conversation_id, M.c.direction))).all()
            llm = (await conn.execute(sa.select(
                L.c.conversation_id, sa.func.count(), sa.func.coalesce(sa.func.sum(L.c.cost_inr), 0.0)).where(
                L.c.conversation_id.in_(in_account)).group_by(L.c.conversation_id))).all()
        return {"tenant": tenant_id, **self._count(rows, writes, messages, llm)}

    def _count(self, rows, writes, messages, llm) -> dict[str, Any]:
        by_ndr: dict[str, list] = defaultdict(list)
        for r in rows:
            by_ndr[r["ndr_id"]].append(r)
        writes = [w for w in writes if w["ndr_id"] in by_ndr]
        confirmed: dict[str, list[str]] = defaultdict(list)
        for w in writes:
            if w["status"] in CONFIRMED:
                confirmed[w["ndr_id"]].append(w["action"])

        total: Counter = Counter()
        endings: Counter = Counter()
        fixes: Counter = Counter()
        groups: dict[str, dict[str, Counter]] = {name: defaultdict(Counter) for name in ("reason", "language", "brand")}
        minutes: list[float] = []
        for ndr_id, chats in by_ndr.items():
            total["failed"] += 1
            contact = _first(c["first_contact_at"] for c in chats)
            if contact is None:
                continue
            failed_at = as_utc(chats[0]["failed_at"])
            end = ending([c["state"] for c in chats], any(c["needs_attention"] for c in chats), confirmed[ndr_id])
            facts = {
                "contacted": True, "replied": any(c["last_customer_at"] for c in chats),
                "resolved": end in RESOLVED, "rescued": end == "rescued",
                "contacted_in_time": contact - failed_at <= CONTACT_GOAL,
                "reminded": any(c["reminder_sent_at"] for c in chats),
                "handed_over": any(c["handoff_at"] for c in chats),
                "opted_out": any(c["state"] == eng.OPTED_OUT for c in chats),
            }
            hits = [name for name, true in facts.items() if true]
            total.update(hits)
            endings[end] += 1
            if end == "rescued":
                fixes.update({w for w in confirmed[ndr_id] if w in RESCUES})
            resolved_at = _first(c["resolved_at"] for c in chats)
            if end in RESOLVED and resolved_at:
                minutes.append(max(0.0, (resolved_at - failed_at).total_seconds() / 60))
            for name, column in (("reason", "reason_code"), ("language", "language"), ("brand", "brand")):
                groups[name][chats[0][column] or ""].update(hits)

        conv_ids = {r["conv_id"] for r in rows if r["conv_id"]}
        sent = sum(n for conv_id, direction, n in messages if direction == "out" and conv_id in conv_ids)
        received = sum(n for conv_id, direction, n in messages if direction == "in" and conv_id in conv_ids)
        calls = [(n, inr) for conv_id, n, inr in llm if conv_id in conv_ids]
        llm_inr = sum(inr for _, inr in calls)
        rate = self.svc.settings.whatsapp_inr_per_msg
        spent = sent * rate + llm_inr
        keys = ("contacted", "replied", "resolved", "rescued")
        return {
            "failed": total["failed"], **{k: total[k] for k in (
                *keys, "contacted_in_time", "reminded", "handed_over", "opted_out")},
            "endings": {k: endings[k] for k in ENDINGS}, "fixes": {k: fixes[k] for k in RESCUES},
            "minutes_to_resolve": {
                "count": len(minutes), "median": round(statistics.median(minutes), 1) if minutes else None,
                "p90": round(sorted(minutes)[math.ceil(0.9 * len(minutes)) - 1], 1) if minutes else None},
            "writes": {
                "total": len(writes), "confirmed": sum(w["status"] in CONFIRMED for w in writes),
                "retries": sum(max(0, w["attempts"] - 1) for w in writes),
                "verified": sum(w["status"] == "verified" for w in writes),
                "unconfirmed": sum(w["status"] in ("pending", "unknown") for w in writes),
                "rejected": sum(w["status"] == "rejected" for w in writes)},
            "llm": {"calls": sum(n for n, _ in calls), "customer_messages": received, "inr": round(llm_inr, 4)},
            "cost": {"messages": sent, "inr_per_message": rate, "inr": round(spent, 2),
                     "per_rescue": round(spent / total["rescued"], 2) if total["rescued"] else None},
            "by": {name: [{"key": key, **{k: n[k] for k in keys}} for key, n in sorted(
                group.items(), key=lambda item: (-item[1]["contacted"], item[0]))] for name, group in groups.items()},
        }
