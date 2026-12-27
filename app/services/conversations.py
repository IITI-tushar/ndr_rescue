"""Conversation service: persistence, the write-back outbox and the per-shipment timeline.

Wraps the DB-free agent (``app.agent.runner``) with everything that has to survive a restart:

* a conversation row per NDR contact attempt (state, language, draft, engine context)
* every message, and an ordered **timeline** of events per (tenant, AWB)
* the **outbox**: each TMS write is recorded *before* the first POST (unique per idempotency key),
  then marked succeeded / verified / unknown / rejected. The sweeper retries ``unknown`` and stale
  ``pending`` rows with the *same* key, so a lost response can never double-book.
* the opt-out registry (phone hash) and per-conversation locks

Every outbound text goes through the promise guard before it is stored or returned.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from app import db
from app.agent import engine as eng
from app.agent.llm import worth_asking
from app.agent.nlu import NLU
from app.agent.runner import TurnResult, make_ctx, run_turn, start_turn, timer_turn
from app.agent.templates import render
from app.crypto import decrypt, encrypt, phone_hash
from app.safety import mask_phone, mask_text, promise_violations
from app.settings import Settings
from app.timeutil import IST, as_utc, iso_utc, parse_iso, utcnow
from app.tms import RateLimiter, TMSClient, TMSError, WriteEvent
from app.tms.client import AttemptInfo, Priority, key_fingerprint

log = logging.getLogger("conversations")

# Chats that are not with a real customer. The sandbox gives every NDR it creates the same phone number, so one STOP in
# a test would otherwise silence every later one: these do not look at the phone-level opt-out list.
TEST_CHANNELS = ("eval", "demo", "sim")
UNTIMED_CHANNELS = ("eval", "sim")  # no no-reply timers: see ``Services.timer_due``
TERMINAL_STATES = {eng.RESOLVED, eng.OPTED_OUT, eng.CLOSED, eng.HANDOFF, eng.SUPPRESSED}


class NotFound(Exception):
    pass


class UpstreamUnavailable(Exception):
    pass


class OptedOut(Exception):
    """This customer said STOP. Nobody may message them, the desk included."""


class AlreadyContacted(Exception):
    """Someone else (webhook, poller, eval hook, another process) already opened this NDR's conversation."""


CALL_HOURS = (9, 21)
BACKGROUND_DEADLINE_S = 120.0  # background TMS calls may wait long for a free slot, then still deserve retries


class Services:
    """Shared dependencies. One instance per process, created in the app lifespan."""

    def __init__(
        self,
        *,
        engine: AsyncEngine,
        settings: Settings,
        limiter: RateLimiter,
        http: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.engine = engine
        self.settings = settings
        self.limiter = limiter
        self.http = http
        self.transport = transport
        self.clock = clock
        self._locks: dict[str, asyncio.Lock] = {}
        self._upsert_lock = asyncio.Lock()  # concurrent first contact for one tenant/NDR must not race
        self.outbox_dirty = True  # writes may be unconfirmed; lets the sweeper skip the database when idle
        self.activity = asyncio.Event()  # a chat changed: the timer loop recomputes what is due next
        self.llm = None  # an app.agent.llm.LLMClassifier when LLM_FALLBACK_ENABLED

    # ------------------------------------------------------------------ plumbing

    def lock(self, conv_id: str) -> asyncio.Lock:
        return self._locks.setdefault(conv_id, asyncio.Lock())

    def now_ist(self) -> tuple[Any, float]:
        now = self.clock().astimezone(IST)
        return now.date(), now.hour + now.minute / 60

    def tms(self, api_key: str, *, hook: Callable[[WriteEvent], Any] | None = None,
            observer: Callable[[AttemptInfo], None] | None = None, deadline_s: float | None = None) -> TMSClient:
        s = self.settings
        return TMSClient(
            api_key, base_url=s.tms_base_url, limiter=self.limiter, http=self.http,
            transport=None if self.http else self.transport,
            timeout_s=s.tms_request_timeout_s, deadline_s=deadline_s or s.tms_call_deadline_s,
            write_hook=hook, observer=observer,
        )

    # ------------------------------------------------------------------ timeline

    async def log_event(self, conn, tenant_id: str, awb: str, conv_id: str | None, type_: str,
                        detail: dict[str, Any] | None = None) -> None:
        await conn.execute(sa.insert(db.events).values(
            tenant_id=tenant_id, awb=awb, conversation_id=conv_id, type=type_, detail=detail or {},
            created_at=self.clock()))

    async def _log_many(self, conn, tenant_id: str, awb: str, conv_id: str,
                        events: list[tuple[str, dict[str, Any]]]) -> None:
        for type_, detail in events:
            await self.log_event(conn, tenant_id, awb, conv_id, type_, detail)

    # ------------------------------------------------------------------ tenants

    async def upsert_tenant(self, api_key: str, *, name: str = "eval", is_demo: bool = False) -> str:
        tid = key_fingerprint(api_key)
        async with self._upsert_lock, self.engine.begin() as conn:
            row = (await conn.execute(sa.select(db.tenants.c.id).where(db.tenants.c.id == tid))).first()
            if row is None:
                await conn.execute(sa.insert(db.tenants).values(
                    id=tid, name=name, api_key_enc=encrypt(api_key), is_demo=is_demo, created_at=self.clock()))
            else:  # keep the stored key fresh (it is the same key; re-encrypt after an APP_SECRET change)
                values: dict[str, Any] = {"api_key_enc": encrypt(api_key)}
                if is_demo:
                    values.update(is_demo=True, name=name)
                await conn.execute(sa.update(db.tenants).where(db.tenants.c.id == tid).values(**values))
        return tid

    async def _api_key(self, tenant_id: str) -> str:
        async with self.engine.connect() as conn:
            enc = (await conn.execute(sa.select(db.tenants.c.api_key_enc).where(db.tenants.c.id == tenant_id))).scalar()
        key = decrypt(enc)
        if not key:
            raise NotFound("tenant key is unavailable")
        return key

    # ------------------------------------------------------------------ start

    async def start_conversation(self, api_key: str, awb: str, *, channel: str = "eval", source: str = "eval",
                                 suppress_settled: bool = False,
                                 use_phone_registry: bool | None = None,
                                 first_contact: bool = False, ndr: dict[str, Any] | None = None,
                                 human: bool = False) -> tuple[str, list[str]]:
        """Fetch the NDR + shipment, create the conversation and send the opener.

        The TMS's per-shipment ``opted_out`` always wins. The phone-hash registry (STOP on one shipment
        silences that phone everywhere) does not apply to ``TEST_CHANNELS``.

        ``first_contact`` is the background intake: it only uses spare TMS capacity, and raises
        ``AlreadyContacted`` unless the stored NDR is still waiting for its first message. It passes the
        ``ndr`` event it has just read, which saves a call. The shipment is always read fresh.

        ``human`` opens the chat for the desk: no opener, and the bot is silent from the start. Raises
        ``OptedOut``, or ``AlreadyContacted`` if the bot was faster.
        """
        if use_phone_registry is None:
            use_phone_registry = channel not in TEST_CHANNELS
        tenant_id = await self.upsert_tenant(api_key)
        priority = Priority.POLL if first_contact else Priority.READ
        tms = self.tms(api_key, deadline_s=BACKGROUND_DEADLINE_S if first_contact else None)
        try:
            ndr = ndr or await tms.get_ndr(awb, priority=priority)
            if ndr is None:
                raise NotFound(f"no NDR for {awb}")
            shipment = await tms.get_shipment(awb, priority=priority)
        except TMSError as exc:
            if getattr(exc, "status", None) in (404,):
                raise NotFound(f"no shipment {awb}") from exc
            raise UpstreamUnavailable(str(exc)) from exc
        finally:
            if self.http is None:
                await tms.aclose()

        today, hour = self.now_ist()
        customer = ndr.get("customer") or {}
        phone = customer.get("phone") or ""
        p_hash = phone_hash(phone) if phone else None

        ctx = make_ctx(ndr, shipment, today=today, now_hour=hour)
        if suppress_settled is False and ctx.state == eng.SUPPRESSED and not shipment.get("opted_out"):
            ctx.state = eng.START  # eval hooks: talk even if the shipment was already handled
        opted_out = bool(shipment.get("opted_out"))
        if not opted_out and p_hash and use_phone_registry:
            async with self.engine.connect() as conn:
                opted_out = (await conn.execute(sa.select(db.opt_outs.c.phone_hash).where(
                    db.opt_outs.c.tenant_id == tenant_id, db.opt_outs.c.phone_hash == p_hash))).first() is not None
        if opted_out:
            ctx.state = eng.SUPPRESSED

        conv_id = secrets.token_hex(16)
        if human:
            if opted_out:
                raise OptedOut(awb)
            ctx.state = eng.HUMAN
            result = TurnResult(lang=ctx.lang, events=[("TAKEOVER", {})])
        else:
            result = start_turn(ctx)
        texts = self._guard(result.texts, ctx.lang)

        async with self._upsert_lock, self.engine.begin() as conn:
            ndr_row_id, created = await self._upsert_ndr(conn, tenant_id, ndr, shipment, source)
            if created:
                await self.log_event(conn, tenant_id, awb, conv_id, "NDR_INGESTED", {
                    "ndr_id": ndr["ndr_id"], "reason": ndr.get("reason_code"), "source": source})
            # Claim the NDR in the same transaction as the conversation, so the webhook, the poller and a second
            # process during a deploy cannot each send a first message.
            t = db.ndrs
            claim = sa.update(t).where(t.c.id == ndr_row_id).values(contact_state="started")
            if first_contact:
                claim = claim.where(t.c.contact_state == "new")
            elif human:
                claim = claim.where(sa.func.coalesce(t.c.contact_state, "backlog") != "started")
            if (await conn.execute(claim)).rowcount == 0:
                raise AlreadyContacted(awb)
            now = self.clock()
            await conn.execute(sa.insert(db.conversations).values(
                id=conv_id, tenant_id=tenant_id, ndr_row_id=ndr_row_id, awb=awb, ndr_id=ndr["ndr_id"],
                brand=ndr.get("brand"), reason_code=ndr.get("reason_code"), channel=channel,
                chat_token=secrets.token_urlsafe(16), state=ctx.state, language=ctx.lang, ctx=ctx.to_json(),
                draft=ctx.draft, human_takeover=human,
                first_contact_at=now if texts else None, last_bot_at=now if texts else None,
                created_at=now, updated_at=now))
            await self._log_many(conn, tenant_id, awb, conv_id, result.events)
            await self._store_out(conn, tenant_id, awb, conv_id, texts, ctx.lang, result.keys)
        self.activity.set()
        return conv_id, texts

    async def _upsert_ndr(self, conn, tenant_id: str, ndr: dict, shipment: dict, source: str) -> tuple[int, bool]:
        """Returns (row id, whether the row is new)."""
        existing = (await conn.execute(sa.select(db.ndrs.c.id).where(
            db.ndrs.c.tenant_id == tenant_id, db.ndrs.c.ndr_id == ndr["ndr_id"]))).first()
        if existing:
            return existing[0], False
        values = self.ndr_values(tenant_id, ndr, source, address=shipment.get("address"))
        res = await conn.execute(sa.insert(db.ndrs).values(**values))
        return res.inserted_primary_key[0], True

    def ndr_values(self, tenant_id: str, ndr: dict, source: str, *, address: dict | None = None,
                   contact_state: str | None = None) -> dict[str, Any]:
        """One TMS NDR event as an ``ndrs`` row. The phone is stored encrypted, hashed and masked, never raw."""
        customer = ndr.get("customer") or {}
        phone = customer.get("phone") or ""
        addr = address or ndr.get("address") or {}
        attempted = ndr.get("attempted_at")
        return dict(
            tenant_id=tenant_id, ndr_id=ndr["ndr_id"], awb=ndr["awb"], brand=ndr.get("brand"),
            reason_code=ndr.get("reason_code"), courier_remark=ndr.get("courier_remark"),
            attempt_no=ndr.get("attempt_no"),
            attempted_at=parse_iso(attempted) if attempted else None,
            payment_mode=ndr.get("payment_mode"), cod_amount=ndr.get("cod_amount"),
            customer_name=customer.get("name"), phone_enc=encrypt(phone) if phone else None,
            phone_hash=phone_hash(phone) if phone else None,
            phone_masked=mask_phone(phone), preferred_language=customer.get("preferred_language"),
            city=addr.get("city"), pincode=addr.get("pincode"), address=addr, items=ndr.get("items"),
            source=source, contact_state=contact_state, ingested_at=self.clock())

    # ------------------------------------------------------------------ messages

    async def _store_in(self, conn, tenant_id: str, awb: str, conv_id: str, text: str, lang: str | None) -> None:
        await conn.execute(sa.insert(db.messages).values(
            conversation_id=conv_id, direction="in", author="customer", text=text, language=lang,
            created_at=self.clock()))
        await self.log_event(conn, tenant_id, awb, conv_id, "MSG_IN", {"preview": mask_text(text)[:80]})

    async def _store_out(self, conn, tenant_id: str, awb: str, conv_id: str, texts: list[str], lang: str,
                         keys: list[str] | None = None, *, author: str = "bot") -> None:
        for i, text in enumerate(texts):
            key = keys[i] if keys and i < len(keys) else None
            await conn.execute(sa.insert(db.messages).values(
                conversation_id=conv_id, direction="out", author=author, text=text, language=lang,
                meta={"key": key} if key else None, created_at=self.clock()))
            await self.log_event(conn, tenant_id, awb, conv_id, "HUMAN_MSG" if author == "human" else "MSG_OUT",
                                 {"preview": mask_text(text)[:80]})

    def _guard(self, texts: list[str], lang: str) -> list[str]:  # noqa: D401
        """Last line of defence: nothing that promises a discount/refund ever leaves the building."""
        safe = []
        for text in texts:
            if promise_violations(text):
                log.error("blocked an outbound message that read as a promise")
                text = render("handoff", lang)
            safe.append(text)
        return safe

    # ------------------------------------------------------------------ turns

    async def _load(self, conn, conv_id: str):
        row = (await conn.execute(sa.select(db.conversations).where(db.conversations.c.id == conv_id))).mappings().first()
        if row is None:
            raise NotFound(f"conversation {conv_id} not found")
        return row

    def _ctx(self, row) -> eng.Ctx:
        today, hour = self.now_ist()
        ctx = eng.Ctx.from_json(row["ctx"], today=today, now_hour=hour)
        if row["human_takeover"]:  # the column decides; a bot turn that was running may have saved another state
            ctx.state = eng.HUMAN
        return ctx

    async def handle_message(self, conv_id: str, text: str, *, nlu: NLU | None = None) -> list[str]:
        """``nlu``: the meaning of a key pressed on a call; ``text`` is then only what the chat shows."""
        async with self.lock(conv_id):
            async with self.engine.connect() as conn:
                row = await self._load(conn, conv_id)
            ctx = self._ctx(row)
            tenant_id, awb, ndr_id = row["tenant_id"], row["awb"], row["ndr_id"]
            lang_before = ctx.lang

            pending_events: list[tuple[str, dict[str, Any]]] = []
            hook = self._outbox_hook(tenant_id, conv_id, ndr_id, pending_events)
            tms = self.tms(await self._api_key(tenant_id), hook=hook,
                           observer=lambda a: pending_events.append(self._attempt_event(a)) if a.idem_key else None)
            try:
                classifier = self._classifier(conv_id) if self.llm is not None and row["channel"] != "sim" else None
                result = await run_turn(ctx, tms, awb, ndr_id, text, classifier=classifier, nlu=nlu)
            finally:
                if self.http is None:
                    await tms.aclose()
            return await self._finish(row, ctx, result, pending_events, incoming=text, lang_before=lang_before)

    def _classifier(self, conv_id: str):
        async def classify(text: str, ctx: eng.Ctx):
            if not worth_asking(text):
                return None
            async with self.engine.connect() as conn:  # one chatty customer must not use up the free tier
                used = (await conn.execute(sa.select(sa.func.count()).select_from(db.llm_calls).where(
                    db.llm_calls.c.conversation_id == conv_id))).scalar()
            if used >= self.settings.llm_max_calls_per_conversation:
                return None
            res = await self.llm.classify(text, confirming=ctx.state == eng.AWAIT_CONFIRM, names=(ctx.name,))
            if not res.called:
                return res.label
            async with self.engine.begin() as conn:
                await conn.execute(sa.insert(db.llm_calls).values(
                    conversation_id=conv_id, provider=res.provider, model=res.model, input_tokens=res.input_tokens,
                    output_tokens=res.output_tokens, cost_inr=res.cost_inr, latency_ms=res.latency_ms, ok=res.ok,
                    created_at=self.clock()))
            return res.label

        return classify

    async def tick(self, conv_id: str) -> list[str]:
        """Drive the no-reply path on demand: first call sends the reminder, the next hands over to ops."""
        async with self.lock(conv_id):
            async with self.engine.connect() as conn:
                row = await self._load(conn, conv_id)
            ctx = self._ctx(row)
            result = timer_turn(ctx, "handoff" if ctx.reminded else "reminder")
            return await self._finish(row, ctx, result, [], incoming=None, lang_before=ctx.lang)

    def timer_due(self, row) -> datetime | None:
        """When the no-reply timer of this conversation fires. None: nothing to wait for.

        Eval-hook conversations have no timers: a grader may pause between turns, and a handoff would
        silence the bot in the middle of the test. Simulated customers fire theirs themselves.
        """
        return None if row["channel"] in UNTIMED_CHANNELS else self._silence_ends(row)

    def _silence_ends(self, row) -> datetime | None:
        if row["human_takeover"] or row["state"] not in (eng.AWAIT_INFO, eng.AWAIT_CONFIRM):
            return None
        last_bot, last_customer = as_utc(row["last_bot_at"]), as_utc(row["last_customer_at"])
        if last_bot is None or (last_customer is not None and last_customer > last_bot):
            return None
        reminded = (row["ctx"] or {}).get("reminded")
        s = self.settings
        if (row["ctx"] or {}).get("call") == "ringing":
            return last_bot + timedelta(seconds=s.call_ring_sec)
        return last_bot + timedelta(seconds=s.handoff_after_sec if reminded else s.reminder_after_sec)

    async def run_timer(self, conv_id: str, *, skip_wait: bool = False) -> bool:
        """Send the one reminder, place the one call, or hand over to ops, if that is (still) due. Re-checked under the lock.
        ``skip_wait``: do it now, for demo and simulated chats."""
        async with self.lock(conv_id):
            async with self.engine.connect() as conn:
                row = await self._load(conn, conv_id)
            due, now = self._silence_ends(row) if skip_wait else self.timer_due(row), self.clock()
            if due is None or (due > now and not skip_wait):
                return False
            ctx = self._ctx(row)
            # After a long outage a reminder would arrive out of the blue: give the case to a person instead.
            stale = now - as_utc(row["last_bot_at"]) > timedelta(hours=self.settings.contact_max_age_h)
            kind = "handoff" if ctx.reminded or stale else "reminder"
            if kind == "handoff" and not stale and self._may_call(row, ctx, any_time=skip_wait):
                kind = "call"
            result = timer_turn(ctx, kind)
            await self._finish(row, ctx, result, [], incoming=None, lang_before=ctx.lang)
            return True

    def _may_call(self, row, ctx: eng.Ctx, *, any_time: bool) -> bool:
        """One call per chat, and only by day (IST). ``any_time``: someone plays the customer on /demo."""
        return (self.settings.voice_call_enabled and ctx.call == "" and row["channel"] not in UNTIMED_CHANNELS
                and (any_time or CALL_HOURS[0] <= ctx.now_hour < CALL_HOURS[1]))

    async def _finish(self, row, ctx: eng.Ctx, result: TurnResult, pending: list, *, incoming: str | None,
                      lang_before: str) -> list[str]:
        """Store a finished bot turn and return what the customer gets.

        A takeover does not wait for a running turn (that can take as long as the TMS does). So the turn looks
        once more here, with the row locked: if the desk took over meanwhile, the reply is dropped and only
        what really happened (the customer's message, a TMS write) is recorded. Only the one confirmation
        after a STOP still goes out, and that also ends the takeover.
        """
        async with self.engine.begin() as conn:
            t, now = db.conversations, self.clock()
            await conn.execute(sa.update(t).where(t.c.id == row["id"]).values(updated_at=now))  # locks the row
            taken = (await conn.execute(sa.select(t.c.human_takeover).where(t.c.id == row["id"]))).scalar()
            texts = await self._store_turn(conn, row, ctx, result, pending, incoming, lang_before, now,
                                           silent=bool(taken) and ctx.state != eng.OPTED_OUT)
        self.activity.set()
        return texts

    async def _store_turn(self, conn, row, ctx: eng.Ctx, result: TurnResult, pending: list, incoming: str | None,
                          lang_before: str, now: datetime, *, silent: bool) -> list[str]:
        tenant_id, awb, conv_id = row["tenant_id"], row["awb"], row["id"]
        texts = self._guard(result.texts, ctx.lang)
        held, texts = (texts, []) if silent else ([], texts)
        fields: dict[str, Any] = dict(
            state=eng.HUMAN if silent else ctx.state, language=ctx.lang, draft=ctx.draft, ctx=ctx.to_json())
        if incoming is not None:
            fields["last_customer_at"] = now
        if texts or "call" in result.keys:  # the silence counts from here
            fields["last_bot_at"] = now
        if texts and "reminder" in result.keys:
            fields["reminder_sent_at"] = now
        if ctx.state == eng.HANDOFF and row["handoff_at"] is None:
            fields["handoff_at"] = now
        if ctx.state in (eng.RESOLVED, eng.OPTED_OUT, eng.CLOSED) and row["resolved_at"] is None:
            fields["resolved_at"] = now
        if ctx.state == eng.OPTED_OUT and row["state"] != eng.OPTED_OUT:  # nobody can write to them now: nothing left to do
            fields.update(human_takeover=False, needs_attention=False, attention_reason=None)
        elif incoming is not None and ctx.state == eng.CLOSED and row["state"] == eng.CLOSED:
            fields.update(needs_attention=True,  # the bot stays silent in a closed chat, so a person has to look
                          attention_reason=row["attention_reason"] or "wrote_after_close")
        if result.attention:
            fields.update(needs_attention=True, attention_reason=result.attention)
        okay = [w for w in result.writes if w.get("ok")]
        if okay:
            fields["outcome"] = okay[-1]["action"]
            fields["outcome_detail"] = {"writes": [{k: w.get(k) for k in ("action", "replayed", "verified")}
                                                   for w in okay]}

        if incoming is not None:
            await self._store_in(conn, tenant_id, awb, conv_id, incoming, lang_before)
        await self._log_many(conn, tenant_id, awb, conv_id, result.events)
        await self._log_many(conn, tenant_id, awb, conv_id, pending)
        for text in held:
            await self.log_event(conn, tenant_id, awb, conv_id, "BOT_REPLY_HELD", {"preview": mask_text(text)[:80]})
        await self._store_out(conn, tenant_id, awb, conv_id, texts, ctx.lang, result.keys)
        await conn.execute(sa.update(db.conversations).where(db.conversations.c.id == conv_id).values(**fields))
        if ctx.state == eng.OPTED_OUT:  # also when the TMS write failed: the customer's word counts, not its answer
            await self._register_opt_out(conn, tenant_id, awb, row["ndr_row_id"])
        return texts

    async def _register_opt_out(self, conn, tenant_id: str, awb: str, ndr_row_id: int) -> None:
        p_hash = (await conn.execute(sa.select(db.ndrs.c.phone_hash).where(db.ndrs.c.id == ndr_row_id))).scalar()
        if not p_hash:
            return
        exists = (await conn.execute(sa.select(db.opt_outs.c.phone_hash).where(
            db.opt_outs.c.tenant_id == tenant_id, db.opt_outs.c.phone_hash == p_hash))).first()
        if not exists:
            await conn.execute(sa.insert(db.opt_outs).values(
                tenant_id=tenant_id, phone_hash=p_hash, awb=awb, created_at=self.clock()))

    # ------------------------------------------------------------------ outbox

    @staticmethod
    def _attempt_event(a: AttemptInfo) -> tuple[str, dict[str, Any]]:
        return "TMS_WRITE_ATTEMPT", {"n": a.attempt, "http": a.status, "ms": a.elapsed_ms, "path": a.path.rsplit("/", 1)[-1]}

    def _outbox_hook(self, tenant_id: str, conv_id: str, ndr_id: str, pending: list):
        """Bookkeeping for each write: the row is inserted *before* the first POST."""

        async def hook(ev: WriteEvent) -> None:
            self.outbox_dirty = True
            async with self.engine.begin() as conn:
                t = db.tms_writes
                existing = (await conn.execute(sa.select(t.c.id, t.c.status, t.c.attempts).where(
                    t.c.tenant_id == tenant_id, t.c.idem_key == ev.idem_key))).first()
                if ev.stage == "intent":
                    if existing is None:
                        await conn.execute(sa.insert(t).values(
                            tenant_id=tenant_id, awb=ev.awb, ndr_id=ndr_id, conversation_id=conv_id, action=ev.action,
                            idem_key=ev.idem_key, payload={**ev.payload, "scope": ev.scope}, status="pending",
                            created_at=self.clock(), updated_at=self.clock()))
                    return
                status = {"succeeded": "succeeded", "verified": "verified", "unknown": "unknown",
                          "rejected": "rejected"}[ev.stage]
                values = dict(status=status, attempts=(existing[2] if existing else 0) + max(ev.attempts, 1),
                              last_error=ev.error, updated_at=self.clock())
                if ev.response is not None:
                    values["response"] = {k: ev.response.get(k) for k in ("status", "payment_mode", "next_attempt")}
                await conn.execute(sa.update(t).where(t.c.tenant_id == tenant_id, t.c.idem_key == ev.idem_key)
                                   .values(**values))
            kind = {"succeeded": "TMS_WRITE_OK", "verified": "TMS_WRITE_VERIFIED", "unknown": "TMS_WRITE_UNKNOWN",
                    "rejected": "TMS_WRITE_REJECTED"}[ev.stage]
            pending.append((kind, {"action": ev.action, "replay": ev.replayed, "error": ev.error}))

        return hook

    async def sweep_outbox(self, *, older_than_s: float = 30.0, limit: int = 20) -> int:
        """Retry writes that never got a confirmed answer, with the *same* idempotency key.

        The key is derived from the stored intent, so calling the public method again reproduces it.
        Returns how many rows were resolved.
        """
        cutoff = self.clock().timestamp() - older_than_s
        self.outbox_dirty = False
        async with self.engine.connect() as conn:
            rows = (await conn.execute(sa.select(db.tms_writes).where(
                db.tms_writes.c.status.in_(("pending", "unknown"))).order_by(db.tms_writes.c.id).limit(limit))).mappings().all()
        if rows:
            self.outbox_dirty = True
        resolved = 0
        for row in rows:
            updated = row["updated_at"]
            if updated is not None and updated.replace(tzinfo=updated.tzinfo or utcnow().tzinfo).timestamp() > cutoff:
                continue
            # Under the chat's lock: the desk may be replacing this very write with another one.
            async with self.lock(row["conversation_id"] or f"outbox-{row['id']}"):
                resolved += await self._retry_write(row)
        return resolved

    async def _retry_write(self, row) -> bool:
        t, c = db.tms_writes, db.conversations
        async with self.engine.connect() as conn:
            status = (await conn.execute(sa.select(t.c.status).where(t.c.id == row["id"]))).scalar()
        if status not in ("pending", "unknown"):
            return False
        try:
            api_key = await self._api_key(row["tenant_id"])
        except NotFound:
            return False
        pending: list = []
        tms = self.tms(api_key, hook=self._outbox_hook(row["tenant_id"], row["conversation_id"] or "",
                                                      row["ndr_id"] or "", pending))
        payload = dict(row["payload"])
        scope = payload.pop("scope", row["ndr_id"] or "")
        done = False
        try:
            await _replay(tms, row["action"], row["awb"], payload, scope)
            done = True
        except TMSError as exc:
            log.warning("outbox retry for %s still failing: %s", row["action"], type(exc).__name__)
        finally:
            if self.http is None:
                await tms.aclose()
        async with self.engine.begin() as conn:
            await self._log_many(conn, row["tenant_id"], row["awb"], row["conversation_id"], pending)
            if done:  # what the desk was asked to watch has sorted itself out
                action = "address_update" if row["action"] == "address" else row["action"]
                await conn.execute(sa.update(c).where(c.c.id == row["conversation_id"]).values(
                    outcome=action, resolved_at=sa.func.coalesce(c.c.resolved_at, self.clock())))
                await conn.execute(sa.update(c).where(
                    c.c.id == row["conversation_id"], c.c.attention_reason == "write_unknown").values(
                    needs_attention=False, attention_reason=None))
        return done

    # ------------------------------------------------------------------ reads (eval extras, console)

    async def transcript(self, conv_id: str) -> dict[str, Any]:
        async with self.engine.connect() as conn:
            row = await self._load(conn, conv_id)
            msgs = (await conn.execute(sa.select(db.messages).where(db.messages.c.conversation_id == conv_id)
                                       .order_by(db.messages.c.id))).mappings().all()
        return {
            "conversation_id": conv_id, "awb": row["awb"], "state": row["state"], "language": row["language"],
            "outcome": row["outcome"], "needs_attention": bool(row["needs_attention"]),
            "attention_reason": row["attention_reason"],
            "messages": [{"from": m["author"], "text": m["text"], "key": (m["meta"] or {}).get("key")} for m in msgs],
        }

    async def timeline(self, tenant_id: str, awb: str) -> list[dict[str, Any]]:
        async with self.engine.connect() as conn:
            rows = (await conn.execute(sa.select(db.events).where(
                db.events.c.tenant_id == tenant_id, db.events.c.awb == awb).order_by(db.events.c.id))).mappings().all()
        return [{"at": iso_utc(as_utc(r["created_at"])), "type": r["type"],
                 "detail": r["detail"], "conversation_id": r["conversation_id"]} for r in rows]


async def _replay(tms: TMSClient, action: str, awb: str, payload: dict[str, Any], scope: str):
    if action == "reattempt":
        return await tms.schedule_reattempt(awb, date=payload["date"], slot=payload["slot"], note="NDR rescue bot (retry)",
                                            scope=scope)
    if action == "address":
        return await tms.update_address(awb, line1=payload["line1"], landmark=payload["landmark"],
                                        city=payload["city"], pincode=payload["pincode"], scope=scope)
    if action == "prepaid":
        return await tms.switch_to_prepaid(awb, scope=scope)
    if action == "rto":
        return await tms.confirm_rto(awb, reason="declined", scope=scope)
    if action == "opt_out":
        return await tms.opt_out(awb, scope=scope)
    raise ValueError(f"cannot replay {action}")
