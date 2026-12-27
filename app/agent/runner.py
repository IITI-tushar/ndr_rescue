"""Runs the engine against a real (or fake) TMS: one customer turn at a time.

This is the glue between the pure engine and the outside world. It looks up pincodes when the
engine asks, performs the TMS writes the engine decided on (idempotent, via ``TMSClient``), turns
write failures into safe replies, and renders the final text. It is database-free on purpose:
``services/conversations.py`` wraps it with persistence, the outbox and the timeline, and the eval
harness uses it directly against FakeTMS.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.agent import engine
from app.agent.engine import Action, Ctx, Decision
from app.agent.lang import closest_language, opener_language
from app.agent.llm import apply_label
from app.agent.nlu import NLU, parse
from app.agent.templates import render
from app.brands import Brand, rules_for
from app.tms import TMSClient, TMSClientError, TMSError, TMSWriteUnknown

log = logging.getLogger("agent")

# Which reply belongs to which write, so a partial failure keeps the replies for what did succeed.
_REPLY_ACTION = {
    "address_ok": "address_update", "address_updated": "address_update",
    "prepaid_ok": "prepaid", "prepaid_link": "prepaid",
    "reattempt_ok": "reattempt", "rto_ok": "rto", "opt_out_ok": "opt_out",
}


@dataclass
class TurnResult:
    texts: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    writes: list[dict[str, Any]] = field(default_factory=list)  # {"action", "ok", "replayed", "verified", "idem_key"}
    attention: str | None = None
    unknown: bool = False
    lang: str = "en"


def make_ctx(ndr: dict[str, Any], shipment: dict[str, Any], *, today: date, now_hour: float,
             rules: Brand | None = None) -> Ctx:
    """Build the engine context from a TMS NDR event and its shipment. ``rules`` default to the brand's own."""
    customer = ndr.get("customer") or {}
    addr = shipment.get("address") or ndr.get("address") or {}
    items = ndr.get("items") or []
    city = addr.get("city") or (ndr.get("address") or {}).get("city") or ""
    brand = ndr.get("brand") or shipment.get("brand")
    rules = rules or rules_for(brand)
    ctx = Ctx(
        reason=ndr.get("reason_code", ""), today=today, now_hour=now_hour,
        lang=closest_language(opener_language(customer.get("preferred_language"), city), rules.languages),
        remark=ndr.get("courier_remark") or "", name=customer.get("name") or "there",
        brand=brand or "your brand",
        item=(items[0].get("name") if items else None) or "your order",
        amount=ndr.get("cod_amount") or shipment.get("cod_amount") or 0, city=city, support=rules.support,
        shipment_line1=addr.get("line1") or "", shipment_status=shipment.get("status") or "NDR",
        payment_mode=shipment.get("payment_mode") or "COD", allowed=rules.allowed, tone=rules.tone,
        languages=list(rules.languages),
    )
    # Nothing to do (and nothing to say) if the customer opted out or the case is already settled.
    if shipment.get("opted_out") or ctx.shipment_status in ("RTO_CONFIRMED", "REATTEMPT_SCHEDULED"):
        ctx.state = engine.SUPPRESSED
    return ctx


def _render(ctx: Ctx, d: Decision, extra: dict[str, Any] | None = None) -> tuple[list[str], list[str]]:
    texts, keys = [], []
    for r in d.replies:
        params = {**r.params, **(extra or {})}
        params = {k: v for k, v in params.items() if v is not None}
        texts.append(render(r.key, d.lang, tone=ctx.tone, **params))
        keys.append(r.key)
    return texts, keys


def start_turn(ctx: Ctx) -> TurnResult:
    """Send the opener (no TMS call: the caller already fetched the NDR and shipment)."""
    if ctx.state == engine.SUPPRESSED:
        return TurnResult(lang=ctx.lang, events=[("SUPPRESSED", {})])
    d = engine.opener(ctx)
    ctx.apply(d)
    texts, keys = _render(ctx, d)
    return TurnResult(texts=texts, keys=keys, events=list(d.events), lang=d.lang)


# Given the raw text and the context, return a validated label dict (see app.agent.llm) or None.
Classifier = Callable[[str, Ctx], Awaitable[dict[str, Any] | None]]


async def run_turn(ctx: Ctx, tms: TMSClient, awb: str, ndr_id: str, text: str, *,
                   classifier: Classifier | None = None, nlu: NLU | None = None) -> TurnResult:
    """Handle one customer message end to end and return what to send back. ``nlu``: what it means, if that is
    known already (a key pressed on a call), so the text is not read."""
    if nlu is not None:
        nlu.lang = ctx.lang
        return await _run(ctx, tms, awb, ndr_id, nlu, text=text)
    if ctx.call == "ringing":  # they write instead of picking up
        ctx.call = "missed"
    n = parse(text, ctx.today, ctx.lang)
    n.lang = closest_language(n.lang, ctx.languages)
    return await _run(ctx, tms, awb, ndr_id, n, text=text, classifier=classifier)


async def _run(ctx: Ctx, tms: TMSClient, awb: str, ndr_id: str, n, *, text: str = "",
               classifier: Classifier | None = None) -> TurnResult:
    result = TurnResult(lang=ctx.lang)
    d = engine.decide(ctx, n)

    # Rules found nothing: ask the (optional) classifier, then let the engine decide with its label.
    if d.unknown and classifier is not None:
        label = await classifier(text, ctx)
        confirming = ctx.state == engine.AWAIT_CONFIRM
        n2 = apply_label(copy.deepcopy(n), label, ctx.today, confirming=confirming) if label else None
        if n2 is not None:
            d2 = engine.decide(ctx, n2)
            if not d2.unknown:
                d2.events.insert(0, ("LLM_FALLBACK", {"intent": label["intent"], "confidence": label["confidence"]}))
                d, n = d2, n2

    # The engine asks for a pincode lookup rather than doing I/O itself.
    lookups = 0
    while d.need_pincode and lookups < 3:
        lookups += 1
        pin = d.need_pincode
        try:
            res = await tms.check_pincode(pin)
            ctx.pin_facts[pin] = {"valid": bool(res.get("valid")), "serviceable": bool(res.get("serviceable"))}
        except TMSError as exc:
            # Cannot verify right now. The write itself validates the pincode (NOT_SERVICEABLE), so go on.
            log.warning("pincode check failed (%s); continuing, the write will validate", type(exc).__name__)
            ctx.pin_facts[pin] = {"valid": True, "serviceable": True, "unverified": True}
        d = engine.decide(ctx, n)

    result.events.extend(d.events)
    if d.actions:
        d = await _execute(ctx, tms, awb, ndr_id, d, n, result)
    else:
        texts, keys = _render(ctx, d)
        result.texts, result.keys = texts, keys

    result.attention = d.attention
    result.unknown = d.unknown
    result.lang = d.lang
    ctx.apply(d)
    return result


async def _execute(ctx: Ctx, tms: TMSClient, awb: str, ndr_id: str, d: Decision, n, result: TurnResult) -> Decision:
    succeeded: list[str] = []
    link: str | None = None
    for action in d.actions:
        try:
            wr = await _do(tms, ctx, awb, ndr_id, action)
        except TMSWriteUnknown as exc:
            result.writes.append({"action": action.type, "ok": False, "unknown": True, "idem_key": exc.idem_key})
            return _after_failure(ctx, d, action, "UNKNOWN", succeeded, result, link)
        except TMSClientError as exc:
            result.writes.append({"action": action.type, "ok": False, "code": exc.code})
            return _after_failure(ctx, d, action, exc.code, succeeded, result, link)
        except TMSError:
            result.writes.append({"action": action.type, "ok": False, "unknown": True})
            return _after_failure(ctx, d, action, "UNKNOWN", succeeded, result, link)
        succeeded.append(action.type)
        ctx.done.add(action.type)
        result.writes.append({"action": action.type, "ok": True, "replayed": wr.replayed, "verified": wr.verified,
                              "idem_key": wr.idem_key, "attempts": wr.attempts})
        _fold_shipment(ctx, action, wr.response)
        if action.type == "prepaid":
            link = (wr.response or {}).get("payment_link")
    texts, keys = _render(ctx, d, {"link": link})
    result.texts, result.keys = texts, keys
    return d


def _after_failure(ctx: Ctx, d: Decision, failed: Action, code: str | None, succeeded: list[str],
                   result: TurnResult, link: str | None) -> Decision:
    if failed.type == "opt_out":
        # The customer said STOP: they are opted out whatever the TMS answers. Someone checks the TMS side.
        texts, keys = _render(ctx, d)
        result.texts, result.keys = texts, keys
        d.attention = "write_unknown" if code == "UNKNOWN" else "write_failed"
        return d
    if code == "UNKNOWN":
        ctx.done.add(failed.type)  # it may still land: a different request now is a change, so it goes to a person
    err = engine.on_write_error(ctx, failed, code, d.lang)
    kept = [r for r in d.replies if _REPLY_ACTION.get(r.key) in succeeded]
    err.replies = kept + err.replies
    err.events = list(d.events) + err.events
    texts, keys = _render(ctx, err, {"link": link})
    result.texts, result.keys = texts, keys
    result.events.extend(err.events[len(d.events):])
    return err


def _fold_shipment(ctx: Ctx, action: Action, response: dict[str, Any]) -> None:
    if action.type == "reattempt":
        ctx.shipment_status = "REATTEMPT_SCHEDULED"
    elif action.type == "rto":
        ctx.shipment_status = "RTO_CONFIRMED"
    elif action.type == "prepaid":
        ctx.payment_mode = "PREPAID_PENDING"


async def _do(tms: TMSClient, ctx: Ctx, awb: str, ndr_id: str, action: Action):
    p = action.params
    if action.type == "reattempt":
        return await tms.schedule_reattempt(awb, date=p["date"], slot=p["slot"], note="NDR rescue bot", scope=ndr_id)
    if action.type == "address_update":
        return await tms.update_address(awb, line1=p["line1"], landmark=p["landmark"], city=ctx.city,
                                        pincode=p["pincode"], scope=ndr_id)
    if action.type == "prepaid":
        return await tms.switch_to_prepaid(awb, scope=ndr_id)
    if action.type == "rto":
        return await tms.confirm_rto(awb, reason=p.get("reason", "declined"), scope=ndr_id)
    if action.type == "opt_out":
        return await tms.opt_out(awb, scope=ndr_id)
    raise ValueError(f"unknown action {action.type}")


def timer_turn(ctx: Ctx, kind: str) -> TurnResult:
    """``reminder``: send the one reminder. ``call``: let the one call ring. ``handoff``: no answer, hand to ops."""
    d = {"reminder": engine.remind, "call": engine.ring, "handoff": engine.time_out}[kind](ctx)
    ctx.apply(d)
    texts, keys = _render(ctx, d)
    if kind == "call":
        keys = ["call"]
    return TurnResult(texts=texts, keys=keys, events=list(d.events), attention=d.attention, lang=d.lang)
