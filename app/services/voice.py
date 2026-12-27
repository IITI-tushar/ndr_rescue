"""The one call to a customer who did not answer the reminder.

The pilot has no phone line: the call rings on the customer's chat page and the browser speaks. The numbers in the TMS
sandbox could belong to real people, so nothing here ever dials one. A phone provider would replace only the page: it
needs what ``answer`` and ``press`` return, a few sentences and the keys that work.

A key press is one more customer message with a known meaning. It goes through the same engine, the same question before
a booking and the same write path as the chat, so a call cannot book twice either.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import sqlalchemy as sa

from app import db
from app.agent import engine as eng
from app.agent.nlu import NLU, DayRef
from app.agent.runner import timer_turn
from app.agent.templates import fmt_date, fmt_slot, render
from app.services.conversations import Services

SPEAKS = {"en": "en-IN", "hinglish": "hi-IN", "hi": "hi-IN", "ta": "ta-IN"}
CHOOSE, CONFIRM, OVER = "choose", "confirm", "over"
_WAITING = {eng.AWAIT_INFO: CHOOSE, eng.AWAIT_CONFIRM: CONFIRM}
_TO = {"en": " to ", "hinglish": " se ", "hi": " से ", "ta": " முதல் "}
# How the chat asks for an answer. On a call the keys take its place.
_IN_WRITING = {"en": " Reply Yes or No.", "hinglish": " Haan ya Nahi bataiye.", "hi": " हाँ या नहीं बताइए।",
               "ta": " ஆம் அல்லது இல்லை என்று பதிலளிக்கவும்."}


class NoCall(Exception):
    """Nothing is ringing, or the call is over."""


def ringing(row) -> bool:
    return (row["ctx"] or {}).get("call") == "ringing" and row["state"] in _WAITING and not row["human_takeover"]


def _aloud(text: str, lang: str) -> str:
    """The written signs that a voice would stumble over."""
    return text.replace(" · ", ", ").replace("–", _TO[lang])


def _offers(ctx: eng.Ctx) -> dict[str, tuple[date, str]]:
    """Keys 1 to 4: morning and evening of the next two delivery days. None while the address is still missing."""
    if ctx.reason == "ADDRESS_ISSUE" and "address_update" not in ctx.done:
        return {}
    days = [d for d in eng.window(ctx) if d > ctx.today][:2]
    return {str(i): offer for i, offer in enumerate(((d, slot) for d in days for slot in ("morning", "evening")), 1)}


class Voice:
    def __init__(self, svc: Services):
        self.svc = svc

    async def _open(self, conv_id: str, state: str) -> tuple[Any, eng.Ctx]:
        async with self.svc.engine.connect() as conn:
            row = await self.svc._load(conn, conv_id)
        ctx = self.svc._ctx(row)
        if ctx.call != state:
            raise NoCall(conv_id)
        return row, ctx

    async def answer(self, conv_id: str) -> dict[str, Any]:
        async with self.svc.lock(conv_id):
            row, ctx = await self._open(conv_id, "ringing")
            if not ringing(row):
                raise NoCall(conv_id)
            ctx.call = "answered"
            async with self.svc.engine.begin() as conn:
                await conn.execute(sa.update(db.conversations).where(db.conversations.c.id == conv_id).values(
                    ctx=ctx.to_json(), last_bot_at=self.svc.clock()))  # whoever hangs up without choosing goes to the desk
                await self.svc.log_event(conn, row["tenant_id"], row["awb"], conv_id, "CALL_ANSWERED")
        self.svc.activity.set()
        hello = render("call_hello", ctx.lang, tone=ctx.tone, name=eng._first_name(ctx.name), brand=ctx.brand, item=ctx.item)
        return self._says(ctx, [hello])

    async def decline(self, conv_id: str) -> dict[str, Any]:
        """They do not want to talk to a machine: to the desk at once."""
        async with self.svc.lock(conv_id):
            row, ctx = await self._open(conv_id, "ringing")
            await self.svc._finish(row, ctx, timer_turn(ctx, "handoff"), [], incoming=None, lang_before=ctx.lang)
        return self._says(ctx, [])

    async def press(self, conv_id: str, key: str, step: str | None) -> dict[str, Any]:
        """``step`` is the question the customer heard. A key for an older one (a double click) is not an answer to the
        new one: without this, a second "1" would confirm a booking nobody has read out yet."""
        _, ctx = await self._open(conv_id, "answered")
        n = self._meaning(ctx, key) if step == _WAITING.get(ctx.state) else None
        if n is None:
            return self._says(ctx, [])
        answers = await self.svc.handle_message(conv_id, n.text, nlu=n)
        _, ctx = await self._open(conv_id, "answered")
        if ctx.state == eng.AWAIT_CONFIRM:
            answers = []  # the question itself is said below
        elif ctx.state not in _WAITING and not answers:  # the desk took over while they were on the call
            answers = [render("handoff", ctx.lang)]
        return self._says(ctx, answers)

    def _meaning(self, ctx: eng.Ctx, key: str) -> NLU | None:
        def said(label: str, **flags) -> NLU:
            return NLU(text=f"☎ {key}: {label}", lang=ctx.lang, **flags)

        if ctx.state == eng.AWAIT_CONFIRM:
            return {"1": said("✓", yes=True), "2": said("✗", no=True)}.get(key)
        if key == "9":
            return said("team", human=True)
        if key == "8" and "rto" in ctx.allowed:
            return said("return", rto=True)
        if key in (offers := _offers(ctx)):
            day, slot = offers[key]
            return said(f"{fmt_date(day, ctx.lang)}, {fmt_slot(slot, ctx.lang)}", day=DayRef(day, "explicit"), slot=slot)
        return None

    def _says(self, ctx: eng.Ctx, lines: list[str]) -> dict[str, Any]:
        step, keys, lang = _WAITING.get(ctx.state, OVER), [], ctx.lang
        lines = list(lines)
        if step == CONFIRM:
            question = eng.proposal(ctx)
            lines.append(render(question.key, lang, tone=ctx.tone, **question.params).removesuffix(_IN_WRITING[lang]))
            lines.append(render("call_yes_no", lang))
            keys = ["1", "2"]
        elif step == CHOOSE:
            offers = _offers(ctx)
            lines += [render("call_slot", lang, key=k, date=fmt_date(d, lang), slot=fmt_slot(s, lang))
                      for k, (d, s) in offers.items()] or [render("call_address", lang)]
            keys = [*offers, *(["8"] if "rto" in ctx.allowed else []), "9"]
            if "8" in keys:
                lines.append(render("call_return", lang, key="8"))
            lines.append(render("call_person", lang, key="9"))
        return {"say": [_aloud(text, lang) for text in lines], "voice": SPEAKS[lang], "step": step, "keys": keys}
