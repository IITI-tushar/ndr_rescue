"""What a person at the desk can do: take a chat over, write to the customer, change the delivery, close the case.

* **Taking over is instant.** It does not wait for a bot turn that is still running; that turn notices and keeps
  its reply to itself (``Services._finish``). Everything else here waits for the chat's lock.
* **Manual actions use the bot's write path:** the same outbox, idempotency keys, retries and timeline.
* **One write per action per delivery** holds for people too. Doing it again needs a reason, which is logged, and
  gets its own idempotency key. Asking for what the TMS already shows is not a second write, so a double click
  books once.
* **An opted-out customer cannot be messaged,** and no message may promise money off. There is no override.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import sqlalchemy as sa

from app import db
from app.agent import engine as eng
from app.agent.templates import fmt_date, fmt_slot, render
from app.safety import mask_text, promise_violations
from app.services.console import OPTED_OUT, ROWS, Shipments, row_filter
from app.services.conversations import AlreadyContacted, NotFound, OptedOut, Services, UpstreamUnavailable
from app.tms import TMSClient, TMSClientError, TMSError, TMSWriteUnknown
from app.tms.client import WriteResult

log = logging.getLogger("desk")

C, N, W = db.conversations, db.ndrs, db.tms_writes
SETTLED = ("REATTEMPT_SCHEDULED", "RTO_CONFIRMED")
# A write that never got an answer must not be retried once a later one of the same group replaced it.
_GROUP = {"reattempt": ("reattempt", "rto"), "rto": ("reattempt", "rto"), "address": ("address",), "prepaid": ("prepaid",)}
_REJECTED = {
    "BAD_DATE": "The TMS does not accept that day. Pick another one.",
    "NOT_SERVICEABLE": "The courier does not deliver to that pincode.",
    "BAD_PINCODE": "The TMS does not accept that pincode.",
}


class Refused(Exception):
    """The desk may not do this. ``needs_reason``: it may, if it says why."""

    def __init__(self, message: str, *, status: int = 409, needs_reason: bool = False):
        super().__init__(message)
        self.message, self.status, self.needs_reason = message, status, needs_reason


OPTED_OUT_TEXT = "This customer opted out. Nobody can message them any more."


@dataclass
class Plan:
    """One manual action, checked against the shipment as the TMS shows it now."""

    write: str  # the TMS client's name for the action, as in tms_writes.action
    intent: dict[str, Any]  # what the idempotency key is made of
    send: Callable[[TMSClient, str], Awaitable[WriteResult]]  # (client, scope)
    landed: bool  # the TMS already shows exactly this
    conflict: str | None  # why it needs a reason
    reply: tuple[str, dict[str, Any]]  # template key and parameters for the customer
    log: dict[str, Any]  # for the timeline, without the street address


class Desk:
    def __init__(self, svc: Services, shipments: Shipments):
        self.svc, self.shipments = svc, shipments

    # ------------------------------------------------------------------ plumbing

    async def _load(self, conn, conv_id: str):
        row = (await conn.execute(sa.select(C, OPTED_OUT.label("opted_out")).select_from(ROWS).where(
            C.c.id == conv_id))).mappings().first()
        if row is None:
            raise NotFound("no such chat")
        shipment = self.shipments.cached(row["tenant_id"], row["awb"])
        return row, bool(row["opted_out"] or (shipment or {}).get("opted_out"))

    async def _touch(self, conn, conv_id: str, **values) -> None:
        """Write to the row first: it locks it, so what is read next cannot change under us."""
        await conn.execute(sa.update(C).where(C.c.id == conv_id).values(updated_at=self.svc.clock(), **values))

    async def _held(self, conn, conv_id: str):
        """The chat, locked, if the desk may write in it."""
        await self._touch(conn, conv_id)
        row, opted_out = await self._load(conn, conv_id)
        if opted_out:
            raise Refused(OPTED_OUT_TEXT)
        if not row["human_takeover"]:
            raise Refused("Take over the chat first, so the bot stays silent.")
        return row

    # ------------------------------------------------------------------ take over, release, close

    async def take_over(self, row_id: str) -> str:
        """Silence the bot. For an NDR nobody has messaged this opens an empty chat. Returns the chat's id."""
        async with self.svc.engine.connect() as conn:
            row = (await conn.execute(sa.select(
                N.c.awb, N.c.tenant_id, C.c.id.label("conv_id"), C.c.state).select_from(ROWS).where(
                row_filter(row_id)).order_by(C.c.created_at.desc()).limit(1))).mappings().first()
        if row is None:
            raise NotFound("no such shipment")
        conv_id = row["conv_id"]
        if conv_id is None:
            try:
                conv_id, _ = await self.svc.start_conversation(
                    await self.svc._api_key(row["tenant_id"]), row["awb"], channel="chat", source="desk", human=True)
                return conv_id
            except OptedOut as exc:
                raise Refused(OPTED_OUT_TEXT) from exc
            except UpstreamUnavailable as exc:
                raise Refused("The TMS is not answering. Try again in a minute.", status=502) from exc
            except AlreadyContacted:  # the bot has just written to them: take over that chat
                return await self.take_over(row_id)
        if row["state"] == eng.SUPPRESSED and await self._tms_opted_out(row["tenant_id"], row["awb"]):
            raise Refused(OPTED_OUT_TEXT)  # the bot never wrote: settled already, or opted out in the TMS
        async with self.svc.engine.begin() as conn:
            await self._touch(conn, conv_id)
            conv, opted_out = await self._load(conn, conv_id)
            if opted_out:
                raise Refused(OPTED_OUT_TEXT)
            if not conv["human_takeover"]:
                await self._touch(conn, conv_id, human_takeover=True, state=eng.HUMAN)
                await self._log(conn, conv, "TAKEOVER", {"from": conv["state"]})
        self.svc.activity.set()
        return conv_id

    async def _tms_opted_out(self, tenant_id: str, awb: str) -> bool:
        tms = self.svc.tms(await self.svc._api_key(tenant_id))
        try:
            return bool((await tms.get_shipment(awb)).get("opted_out"))
        except TMSError as exc:
            raise Refused("The TMS is not answering. Try again in a minute.", status=502) from exc
        finally:
            if self.svc.http is None:
                await tms.aclose()

    async def release(self, conv_id: str) -> None:
        """Give the chat back to the bot. It writes nothing by itself: it answers the customer's next message."""
        async with self.svc.lock(conv_id), self.svc.engine.begin() as conn:
            row = await self._held(conn, conv_id)
            if row["first_contact_at"] is None:
                raise Refused("Nobody has written to this customer yet. Write first, or close the case.")
            ctx = self.svc._ctx(row)
            ctx.state = eng.RESOLVED if _settled(ctx) else eng.AWAIT_INFO
            ctx.draft = None  # what the bot proposed before is out of date: a "yes" now must not book it
            # a person was here, so no automatic reminder or call; silence brings the case back
            ctx.reminded, ctx.call = True, "off"
            await self._save(conn, row, ctx, human_takeover=False, needs_attention=False, attention_reason=None,
                             last_bot_at=self.svc.clock())  # the silence counts from now
            await self._log(conn, row, "RELEASE")
        self.svc.activity.set()

    async def close(self, conv_id: str) -> None:
        """The desk is done with this case. If the customer writes again it comes back to the desk."""
        async with self.svc.lock(conv_id), self.svc.engine.begin() as conn:
            await self._touch(conn, conv_id)
            row, _ = await self._load(conn, conv_id)
            if not (row["human_takeover"] or row["needs_attention"] or row["state"] == eng.HANDOFF):
                raise Refused("The bot is handling this chat. Take over first.")
            ctx = self.svc._ctx(row)
            if row["state"] != eng.OPTED_OUT:
                ctx.state = eng.RESOLVED if _settled(ctx) else eng.CLOSED
                ctx.draft = None
            await self._save(conn, row, ctx, human_takeover=False, needs_attention=False, attention_reason=None,
                             resolved_at=row["resolved_at"] or self.svc.clock())
            await self._log(conn, row, "CASE_CLOSED")
        self.svc.activity.set()

    # ------------------------------------------------------------------ write to the customer

    async def send(self, conv_id: str, text: str) -> None:
        text = text.replace("\x00", "").strip()
        if not text:
            raise Refused("Write a message first.", status=422)
        if bad := promise_violations(text):
            raise Refused(f"Not sent. This reads like a promise of a discount or refund: “{bad[0]}”", status=422)
        async with self.svc.lock(conv_id), self.svc.engine.begin() as conn:
            row = await self._held(conn, conv_id)
            await self._message(conn, row, text)

    async def _message(self, conn, row, text: str, key: str | None = None) -> None:
        now = self.svc.clock()
        await self.svc._store_out(conn, row["tenant_id"], row["awb"], row["id"], [text], row["language"],
                                  [key] if key else None, author="human")
        await self._touch(conn, row["id"], last_bot_at=now, first_contact_at=row["first_contact_at"] or now)

    # ------------------------------------------------------------------ change the delivery

    async def act(self, conv_id: str, action: str, *, day: date | None = None, slot: str | None = None,
                  line1: str = "", landmark: str = "", pincode: str = "", reason: str = "") -> str:
        """Returns ``done``, ``already`` (the TMS showed it before, nothing was written or sent) or ``pending``
        (the TMS did not confirm; the sweeper keeps trying with the same key)."""
        async with self.svc.lock(conv_id):  # a bot turn or an earlier click finishes first
            async with self.svc.engine.begin() as conn:
                row = await self._held(conn, conv_id)
            ctx = self.svc._ctx(row)
            pending: list[tuple[str, dict[str, Any]]] = []
            tms = self.svc.tms(
                await self.svc._api_key(row["tenant_id"]),
                hook=self.svc._outbox_hook(row["tenant_id"], conv_id, row["ndr_id"], pending),
                observer=lambda a: pending.append(self.svc._attempt_event(a)) if a.idem_key else None)
            try:
                try:
                    ship = await tms.get_shipment(row["awb"])
                except TMSError as exc:
                    raise Refused("The TMS is not answering, so nothing was changed. Try again in a minute.",
                                  status=502) from exc
                if ship.get("opted_out"):
                    raise Refused(OPTED_OUT_TEXT)
                plan = self._plan(ctx, row, ship, action, day, slot, line1.strip(), landmark.strip(), pincode.strip())
                if plan.landed:
                    return "already"
                scope = await self._claim(row, plan, reason.replace("\x00", "").strip())
                try:
                    result = await plan.send(tms, scope)
                except TMSWriteUnknown:
                    ctx.done.add(action)  # it may still land, so the bot must not book something else after a release
                    async with self.svc.engine.begin() as conn:
                        await self.svc._log_many(conn, row["tenant_id"], row["awb"], conv_id, pending)
                        await self._save(conn, row, ctx, needs_attention=True, attention_reason="write_unknown")
                    return "pending"
                except TMSClientError as exc:
                    async with self.svc.engine.begin() as conn:
                        await self.svc._log_many(conn, row["tenant_id"], row["awb"], conv_id, pending)
                    raise Refused(_REJECTED.get(exc.code or "", f"The TMS refused this ({exc.code or exc.status})."),
                                  status=422) from exc
            finally:
                if self.svc.http is None:
                    await tms.aclose()
            await self._succeeded(row, ctx, action, plan, result, pending)
            return "done"

    def _plan(self, ctx: eng.Ctx, row, ship: dict[str, Any], action: str, day: date | None, slot: str | None,
              line1: str, landmark: str, pincode: str) -> Plan:
        awb, status = row["awb"], ship.get("status")
        booked = ship.get("next_attempt") or {}
        returned = "A return is already confirmed for this order." if status == "RTO_CONFIRMED" else None
        scheduled = None
        if status == "REATTEMPT_SCHEDULED":
            when = fmt_date(date.fromisoformat(booked["date"]), "en") if booked.get("date") else "another day"
            scheduled = f"A new attempt is already booked for {when}, {booked.get('slot') or 'no slot'}."

        if action == "reattempt":
            if day is None or slot is None:
                raise Refused("Pick a day and a slot.", status=422)
            intent = {"date": day.isoformat(), "slot": slot}
            if day not in eng.window(ctx, slot):
                raise Refused("That slot can no longer be booked. Pick another one.", status=422)
            return Plan("reattempt", intent, lambda t, scope: t.schedule_reattempt(
                awb, **intent, note="NDR desk", scope=scope),
                landed=status == "REATTEMPT_SCHEDULED" and booked == intent, conflict=returned or scheduled,
                reply=("reattempt_ok", {"date": fmt_date(day, ctx.lang), "slot": fmt_slot(slot, ctx.lang)}), log=intent)
        if action == "address_update":
            if not (line1 and landmark and pincode):
                raise Refused("House and street, landmark and pincode are all needed.", status=422)
            old = ship.get("address") or {}
            intent = {"line1": line1, "landmark": landmark, "city": old.get("city") or ctx.city, "pincode": pincode}
            return Plan("address", intent, lambda t, scope: t.update_address(awb, **intent, scope=scope),
                        landed=all(old.get(k) == intent[k] for k in ("line1", "landmark", "pincode")),
                        conflict=returned, reply=("address_updated", {}), log={})
        if action == "prepaid":
            return Plan("prepaid", {"mode": "prepaid"}, lambda t, scope: t.switch_to_prepaid(awb, scope=scope),
                        landed=str(ship.get("payment_mode") or "").upper().startswith("PREPAID"),
                        conflict=returned, reply=("prepaid_link", {}), log={})
        if action == "rto":
            return Plan("rto", {}, lambda t, scope: t.confirm_rto(awb, reason="desk", scope=scope),
                        landed=status == "RTO_CONFIRMED", conflict=scheduled, reply=("rto_ok", {}), log={})
        raise ValueError(f"unknown action {action}")

    async def _claim(self, row, plan: Plan, reason: str) -> str:
        """Check the one-write rule and return the scope for the idempotency key.

        Repeating an unconfirmed request keeps its key. A real second write gets a new one: with the old key the
        TMS would replay its first answer and change nothing.
        """
        async with self.svc.engine.begin() as conn:
            await self._touch(conn, row["id"])
            earlier = (await conn.execute(sa.select(W).where(
                W.c.tenant_id == row["tenant_id"], W.c.awb == row["awb"], W.c.ndr_id == row["ndr_id"],
                W.c.action.in_(_GROUP[plan.write])).order_by(W.c.id))).mappings().all()
            counted = [w for w in earlier if w["status"] != "rejected"]
            last = counted[-1] if counted else None
            intent = {**last["payload"]} if last else {}
            scope = intent.pop("scope", row["ndr_id"])
            if last and last["action"] == plan.write and intent == plan.intent and last["status"] in ("pending", "unknown"):
                return scope
            conflict = plan.conflict
            if conflict is None and last:
                conflict = ("An earlier request to the TMS is not confirmed yet. This one would replace it."
                            if last["status"] in ("pending", "unknown") else
                            "This was already changed once for this delivery.")
            if conflict and not reason:
                raise Refused(conflict, needs_reason=True)
            await conn.execute(sa.update(W).where(
                W.c.id.in_([w["id"] for w in earlier if w["status"] in ("pending", "unknown")])).values(
                status="superseded", updated_at=self.svc.clock()))
            await self._log(conn, row, "DESK_ACTION", {
                "action": plan.write, **plan.log, **({"reason": mask_text(reason)[:200], "over": conflict} if conflict else {})})
            return f"{row['ndr_id']}#{len(earlier)}" if earlier else row["ndr_id"]

    async def _succeeded(self, row, ctx: eng.Ctx, action: str, plan: Plan, result: WriteResult, pending: list) -> None:
        ctx.done.add(action)
        if action == "reattempt":
            ctx.shipment_status = "REATTEMPT_SCHEDULED"
        elif action == "rto":
            ctx.shipment_status = "RTO_CONFIRMED"
        elif action == "prepaid":
            ctx.payment_mode = "PREPAID_PENDING"
        key, params = plan.reply
        [text] = self.svc._guard([render(
            key, ctx.lang, tone=ctx.tone, link=(result.response or {}).get("payment_link"), **params)], ctx.lang)
        async with self.svc.engine.begin() as conn:
            await self.svc._log_many(conn, row["tenant_id"], row["awb"], row["id"], pending)
            await self._save(conn, row, ctx, outcome=action, resolved_at=row["resolved_at"] or self.svc.clock(),
                             outcome_detail={"by": "desk", "writes": [
                                 {"action": action, "replayed": result.replayed, "verified": result.verified}]})
            await self._message(conn, row, text, key)

    # ------------------------------------------------------------------ storage

    async def _save(self, conn, row, ctx: eng.Ctx, **values) -> None:
        await self._touch(conn, row["id"], state=ctx.state, ctx=ctx.to_json(), draft=ctx.draft, **values)

    async def _log(self, conn, row, type_: str, detail: dict[str, Any] | None = None) -> None:
        await self.svc.log_event(conn, row["tenant_id"], row["awb"], row["id"], type_, detail)


def _settled(ctx: eng.Ctx) -> bool:
    """Something was achieved, so the bot says "anything else?" instead of asking for a slot again."""
    return bool(ctx.done) or ctx.shipment_status in SETTLED


def bookable(svc: Services) -> list[dict[str, str]]:
    """Every day and slot the TMS would accept now."""
    today, hour = svc.now_ist()
    ctx = eng.Ctx(reason="", today=today, now_hour=hour)
    pairs = [(d, slot) for slot in eng.SLOT_START_HOUR for d in eng.window(ctx, slot)]
    return [{"date": d.isoformat(), "slot": s} for d, s in sorted(pairs, key=lambda p: (p[0], eng.SLOT_START_HOUR[p[1]]))]
