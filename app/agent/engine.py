"""The conversation brain: a pure state machine.

``decide(ctx, nlu)`` takes the conversation context and what the customer's message contains and
returns a :class:`Decision`: the next state, the reply keys to render, and the TMS actions to
perform. It does no I/O (the caller checks pincodes and writes to the TMS), so every behaviour can
be tested and replayed without a network.

States::

    START ─opener─▶ AWAIT_INFO ─(complete, valid request)─▶ AWAIT_CONFIRM ─yes─▶ [write] ─▶ RESOLVED
    any state: STOP → OPTED_OUT · abuse → CLOSED · human request / guard hit → HANDOFF
    the desk takes over → HUMAN: the bot is silent, but STOP still opts the customer out
    no reply: reminder once, one call, then HANDOFF (see ``remind``, ``ring`` and ``time_out``)

Rules that matter (see plan §6):
* A date is never guessed: day without slot (or slot without day) gets one question.
* The TMS accepts today..+3, never Sunday. We never send an invalid date: we *propose* the nearest
  valid one and the customer's "Yes" confirms it. Replies always show the absolute date.
* Yes/no is only read in AWAIT_CONFIRM. "Haan chahiye, kal subah" in AWAIT_INFO is information.
* One write per action type per NDR. A later change goes to a human, so we never double-book.
* Discount/refund/free asks get a no-promise reply and no write.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.agent.nlu import NLU
from app.agent.templates import fmt_date, fmt_fields, fmt_options, fmt_slot

# States
START, AWAIT_INFO, AWAIT_CONFIRM, RESOLVED = "START", "AWAIT_INFO", "AWAIT_CONFIRM", "RESOLVED"
OPTED_OUT, CLOSED, HANDOFF, HUMAN, SUPPRESSED = "OPTED_OUT", "CLOSED", "HANDOFF", "HUMAN", "SUPPRESSED"
SILENT_STATES = {OPTED_OUT, SUPPRESSED, HUMAN, CLOSED, HANDOFF}
OPEN_STATES = {START, AWAIT_INFO, AWAIT_CONFIRM, RESOLVED}

SLOT_START_HOUR = {"morning": 9, "afternoon": 12, "evening": 16}
ALL_ACTIONS = frozenset({"reattempt", "address_update", "prepaid", "rto"})

# Pincode prefix -> the city it normally belongs to. A mismatch only produces a warning.
CITY_PIN_PREFIX = {
    "Mumbai": ("400",), "Pune": ("411",), "Delhi": ("110",), "Lucknow": ("226",), "Bengaluru": ("560",),
    "Chennai": ("600",), "Hyderabad": ("500",), "Coimbatore": ("641",), "Patna": ("800",), "Jaipur": ("302",),
}
MAX_PIN_FAILURES = 2


@dataclass
class Ctx:
    """Everything the engine needs to know. JSON-friendly on purpose (persisted by the service layer)."""

    reason: str
    today: date
    now_hour: float = 12.0  # IST hour of day, for "that slot already started"
    state: str = START
    lang: str = "en"
    remark: str = ""
    name: str = "there"
    brand: str = "your brand"
    item: str = "your order"
    amount: int | float = 0
    city: str = ""
    support: str = "Dellivery help desk"
    shipment_line1: str = ""
    shipment_status: str = "NDR"  # NDR | REATTEMPT_SCHEDULED | RTO_CONFIRMED
    payment_mode: str = "COD"
    draft: dict[str, Any] | None = None
    done: set[str] = field(default_factory=set)  # write actions already completed for this NDR
    pin_fails: int = 0
    reminded: bool = False
    call: str = ""  # "" (not yet) | ringing | answered | missed | off (a person was here, so no automatic call)
    # The brand's rules when the chat started (see app.brands)
    allowed: frozenset[str] = ALL_ACTIONS
    tone: str = "friendly"
    languages: list[str] = field(default_factory=lambda: ["en", "hinglish", "hi", "ta"])
    facts: dict[str, Any] = field(default_factory=dict)  # {"pin": {"411021": {"valid":..,"serviceable":..}}}

    @property
    def pin_facts(self) -> dict[str, dict]:
        return self.facts.setdefault("pin", {})

    def to_json(self) -> dict[str, Any]:
        """Everything except the clock, for the conversations table."""
        data = {k: v for k, v in self.__dict__.items() if k not in ("today", "now_hour")}
        data["done"] = sorted(self.done)
        data["allowed"] = sorted(self.allowed)
        return copy.deepcopy(data)

    @classmethod
    def from_json(cls, data: dict[str, Any], *, today: date, now_hour: float) -> Ctx:
        data = copy.deepcopy(data)
        data["done"] = set(data.get("done") or [])
        data["allowed"] = frozenset(data.get("allowed") or ALL_ACTIONS)
        return cls(today=today, now_hour=now_hour, **data)

    def apply(self, d: Decision) -> None:
        """Fold a decision back into the context (the caller does this once it has acted on it)."""
        self.state, self.lang, self.draft, self.pin_fails = d.state, d.lang, d.draft, d.pin_fails
        if d.reminded:
            self.reminded = True
        if d.call:
            self.call = d.call


@dataclass
class Reply:
    key: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Action:
    type: str  # reattempt | address_update | prepaid | rto | opt_out
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Decision:
    state: str
    lang: str
    draft: dict[str, Any] | None = None
    replies: list[Reply] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    need_pincode: str | None = None  # the caller must look this up, put it in ctx.facts, and decide again
    pin_fails: int = 0
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # timeline entries
    attention: str | None = None  # why a human should look (shown in the console)
    unknown: bool = False  # nothing matched: the caller may try the LLM classifier, then re-decide
    reminded: bool = False
    call: str | None = None  # the new Ctx.call

    @property
    def keys(self) -> list[str]:
        return [r.key for r in self.replies]


# --------------------------------------------------------------------------- dates


def window(ctx: Ctx, slot: str | None = None) -> list[date]:
    """Bookable dates: today..today+3, no Sundays, and today only if the slot has not started."""
    out = []
    for i in range(4):
        d = ctx.today + timedelta(days=i)
        if d.weekday() == 6:
            continue
        if i == 0 and ctx.now_hour >= SLOT_START_HOUR[slot or "evening"]:
            continue
        out.append(d)
    return out


def resolve_slot_date(ctx: Ctx, wanted: date, slot: str) -> tuple[date, str | None]:
    """Return (date to propose, why it moved: None | sunday | limit | passed)."""
    cands = window(ctx, slot)
    if wanted in cands:
        return wanted, None
    last = ctx.today + timedelta(days=3)
    if wanted > last:
        return cands[-1], "limit"
    if wanted.weekday() == 6:
        later = [c for c in cands if c > wanted]
        return (later[0] if later else cands[-1]), "sunday"
    # today and the slot has already started, or a date in the past
    later = [c for c in cands if c > ctx.today]
    return (later[0] if later else cands[-1]), "passed"


def _range_params(ctx: Ctx) -> dict[str, str]:
    cands = window(ctx)
    first, last = cands[0], cands[-1]
    return {"first": fmt_date(first, ctx.lang), "last": fmt_date(last, ctx.lang)}


# --------------------------------------------------------------------------- opener


def _first_name(full: str) -> str:
    return (full or "there").strip().split()[0] if full and full.strip() else "there"


def opener(ctx: Ctx) -> Decision:
    reason, remark = ctx.reason, (ctx.remark or "").lower()
    if reason == "CUSTOMER_NOT_REACHABLE":
        key = "opener_not_reachable"
    elif reason == "FUTURE_DELIVERY_REQUESTED":
        key = "opener_future"
    elif reason == "ADDRESS_ISSUE":
        key = ("opener_address_landmark" if "landmark" in remark
               else "opener_address_pin" if "pincode" in remark else "opener_address_house")
    elif reason == "COD_NOT_READY":
        key = "opener_cod" if "prepaid" in ctx.allowed else "opener_cod_slot"
    elif reason == "CUSTOMER_REFUSED" and "rto" not in ctx.allowed:
        key = "opener_refused_slot"
    elif reason == "CUSTOMER_REFUSED":
        key = "opener_refused_not_ordered" if "not ordered" in remark or "didn" in remark else "opener_refused_door"
    else:
        key = "opener_not_reachable"
    params = {"name": _first_name(ctx.name), "brand": ctx.brand, "item": ctx.item, "amount": _money(ctx.amount),
              **_range_params(ctx)}
    return Decision(state=AWAIT_INFO, lang=ctx.lang, replies=[Reply(key, params)],
                    events=[("CONVERSATION_STARTED", {"opener": key, "lang": ctx.lang})])


def _money(amount: int | float) -> str:
    return f"{amount:,.0f}" if amount else "0"


# --------------------------------------------------------------------------- timers


def remind(ctx: Ctx) -> Decision:
    """Exactly one reminder for a customer who never replied."""
    if ctx.state in SILENT_STATES or ctx.reminded:
        return Decision(state=ctx.state, lang=ctx.lang, draft=ctx.draft, pin_fails=ctx.pin_fails)
    params = {"name": _first_name(ctx.name), "brand": ctx.brand, "item": ctx.item}
    return Decision(state=ctx.state, lang=ctx.lang, draft=ctx.draft, pin_fails=ctx.pin_fails,
                    replies=[Reply("reminder", params)], reminded=True,
                    events=[("REMINDER_SENT", {})])


def ring(ctx: Ctx) -> Decision:
    """The reminder got no answer: one call. What the caller says and which keys work is in app.services.voice."""
    return Decision(state=ctx.state, lang=ctx.lang, draft=ctx.draft, pin_fails=ctx.pin_fails, call="ringing",
                    events=[("CALL_RINGING", {})])


def proposal(ctx: Ctx) -> Reply:
    """The question that is waiting for a yes, to say it again on a call."""
    return _propose(ctx, NLU(text="", lang=ctx.lang), copy.deepcopy(ctx.draft) or {}, ctx.pin_fails).replies[0]


def time_out(ctx: Ctx) -> Decision:
    """No answer to the reminder or the call either: hand over to the ops desk (no message to the customer)."""
    if ctx.state in SILENT_STATES:
        return Decision(state=ctx.state, lang=ctx.lang, draft=ctx.draft, pin_fails=ctx.pin_fails)
    missed = ctx.call == "ringing"
    return Decision(state=HANDOFF, lang=ctx.lang, draft=ctx.draft, pin_fails=ctx.pin_fails, attention="no_reply",
                    call="missed" if missed else None,
                    events=[*([("CALL_MISSED", {})] if missed else []), ("HANDOFF", {"reason": "no_reply"})])


# --------------------------------------------------------------------------- decide


def decide(ctx: Ctx, n: NLU) -> Decision:
    lang = n.lang
    base = dict(lang=lang, draft=copy.deepcopy(ctx.draft), pin_fails=ctx.pin_fails)

    if ctx.state in (OPTED_OUT, SUPPRESSED):
        return Decision(state=ctx.state, **{**base, "lang": ctx.lang})

    # 1. Opt-out wins everywhere, even after a handoff, an abusive message, or while the desk is writing.
    if n.opt_out:
        if "opt_out" in ctx.done:
            return Decision(state=OPTED_OUT, **{**base, "draft": None})
        return Decision(state=OPTED_OUT, **{**base, "draft": None}, replies=[Reply("opt_out_ok")],
                        actions=[Action("opt_out")], events=[("OPTED_OUT", {})])

    if ctx.state == HUMAN:  # keep following the customer's language: the desk's confirmations use it
        return Decision(state=HUMAN, **base)
    if ctx.state in (CLOSED, HANDOFF):  # a human owns it now
        return Decision(state=ctx.state, **{**base, "lang": ctx.lang})

    # 2. Abuse: no argument, polite close, no write.
    if n.abuse:
        return Decision(state=CLOSED, **{**base, "draft": None}, replies=[Reply("abuse_close", {"support": ctx.support})],
                        attention="abusive", events=[("CLOSED", {"reason": "abuse"})])

    # 3. Customer asks for a person.
    if n.human:
        return Decision(state=HANDOFF, **base, replies=[Reply("handoff")], attention="customer_asked_human",
                        events=[("HANDOFF", {"reason": "customer_asked_human"})])

    # 4. Discount / refund / freebie: never promise, offer re-attempt or return instead.
    if n.money:
        state = AWAIT_INFO if ctx.state == START else ctx.state
        return Decision(state=state, **base, replies=[Reply("no_promise" if "rto" in ctx.allowed else "no_promise_slot")],
                        events=[("INTENT", {"intent": "no_promise"})])

    # 5. Off topic: steer back.
    if n.offtopic:
        state = AWAIT_INFO if ctx.state == START else ctx.state
        return Decision(state=state, **base, replies=[_redirect(ctx, lang)], events=[("INTENT", {"intent": "redirect"})])

    if ctx.state == AWAIT_CONFIRM:
        return _on_confirm_turn(ctx, n)
    return _on_info_turn(ctx, n)


# --------------------------------------------------------------------------- draft merging


def _merge_draft(ctx: Ctx, n: NLU, draft: dict[str, Any] | None) -> dict[str, Any]:
    d = copy.deepcopy(draft or {})
    if n.rto and not n.has_address:
        return {"rto": True, "rto_reason": _rto_reason(n)}  # the reason is in *this* message, not the later "yes"
    if n.has_address:
        a = d.setdefault("address", {})
        parts = n.address
        if parts.line1:
            a["line1"] = parts.line1
        if parts.landmark:
            a["landmark"] = parts.landmark
        if parts.pincode:
            a["pincode"] = parts.pincode
        if parts.bad_pincode:
            a["pincode"] = None
            a["bad_pincode"] = parts.bad_pincode
        elif parts.pincode:
            a.pop("bad_pincode", None)
    if n.prepaid:
        d["prepaid"] = True
    if n.has_reattempt:
        r = d.setdefault("reattempt", {})
        if n.day:
            r["date"] = n.day.when.isoformat()
        if n.slot:
            r["slot"] = n.slot
    return d


def _address_is_pincode_fix(ctx: Ctx) -> bool:
    return "pincode" in (ctx.remark or "").lower()


def _requested_actions(d: dict[str, Any]) -> list[str]:
    out = []
    if "address" in d:
        out.append("address_update")
    if d.get("prepaid"):
        out.append("prepaid")
    if "reattempt" in d:
        out.append("reattempt")
    if d.get("rto"):
        out.append("rto")
    return out


def _handoff(ctx: Ctx, n: NLU, why: str, draft: dict[str, Any] | None = None, key: str = "handoff_change") -> Decision:
    return Decision(state=HANDOFF, lang=n.lang, draft=draft, pin_fails=ctx.pin_fails, replies=[Reply(key)],
                    attention=why, events=[("HANDOFF", {"reason": why})])


def _guard(ctx: Ctx, n: NLU, wanted: list[str], draft: dict[str, Any]) -> Decision | None:
    """One write per action per NDR, nothing after RTO, only the brand's allowed actions."""
    for act in wanted:
        if act not in ctx.allowed:
            return _handoff(ctx, n, f"action_not_allowed:{act}", key="handoff")
        if act in ctx.done:
            return _handoff(ctx, n, f"change_after_{act}")
    scheduled = "reattempt" in ctx.done or ctx.shipment_status == "REATTEMPT_SCHEDULED"
    rto_done = "rto" in ctx.done or ctx.shipment_status == "RTO_CONFIRMED"
    if "rto" in wanted and scheduled:
        return _handoff(ctx, n, "rto_after_reattempt")
    if "reattempt" in wanted and (scheduled or rto_done):
        return _handoff(ctx, n, "reattempt_after_rto" if rto_done else "change_after_reattempt")
    if ("address_update" in wanted or "prepaid" in wanted) and rto_done:
        return _handoff(ctx, n, "change_after_rto")
    if "prepaid" in wanted and ctx.payment_mode.upper().startswith("PREPAID"):
        return _handoff(ctx, n, "already_prepaid")
    return None


# --------------------------------------------------------------------------- info turns


def _on_info_turn(ctx: Ctx, n: NLU) -> Decision:
    state = ctx.state
    if not n.has_domain_info:
        return _no_info(ctx, n)

    draft = _merge_draft(ctx, n, ctx.draft if state == AWAIT_INFO else None)
    wanted = _requested_actions(draft)
    blocked = _guard(ctx, n, wanted, draft)
    if blocked:
        return blocked
    return _evaluate(ctx, n, draft, from_confirm=False)


def _no_info(ctx: Ctx, n: NLU) -> Decision:
    base = dict(lang=n.lang, draft=copy.deepcopy(ctx.draft), pin_fails=ctx.pin_fails)
    if ctx.state == RESOLVED:
        key = "thanks_ack" if n.thanks or n.yes else "anything_else"
        return Decision(state=RESOLVED, **base, replies=[Reply(key)], unknown=not (n.thanks or n.yes))
    state = AWAIT_INFO
    if n.yes or n.thanks:  # "Haan chahiye" with nothing else: they want it, we need the day and slot
        return Decision(state=state, **base, replies=[Reply("ask_day_and_slot", _range_params_for(ctx, n.lang))])
    if n.question:
        return Decision(state=state, **base, replies=[_redirect(ctx, n.lang)], unknown=True,
                        events=[("INTENT", {"intent": "unclear_question"})])
    return Decision(state=state, **base, replies=[Reply("clarify", _options(ctx, n.lang))], unknown=True,
                    events=[("INTENT", {"intent": "unclear"})])


def _options(ctx: Ctx, lang: str) -> dict[str, str]:
    return {"options": fmt_options(ctx.allowed, lang)}


def _redirect(ctx: Ctx, lang: str) -> Reply:
    return Reply("redirect", {"brand": ctx.brand, "item": ctx.item, **_options(ctx, lang)})


def _range_params_for(ctx: Ctx, lang: str) -> dict[str, str]:
    cands = window(ctx)
    return {"first": fmt_date(cands[0], lang), "last": fmt_date(cands[-1], lang)}


def _evaluate(ctx: Ctx, n: NLU, draft: dict[str, Any], *, from_confirm: bool) -> Decision:
    """Look at a (merged) draft: ask for what is missing, validate, or propose it for confirmation."""
    lang = n.lang
    pin_fails = ctx.pin_fails
    base = dict(lang=lang, pin_fails=pin_fails)
    rng = _range_params_for(ctx, lang)

    # ---- address
    addr = draft.get("address")
    if addr is not None:
        if _address_is_pincode_fix(ctx) and not addr.get("line1") and ctx.shipment_line1:
            addr["line1"] = ctx.shipment_line1  # a pincode correction keeps the street address we have
        if addr.get("bad_pincode"):
            pin_fails += 1
            events = [("PINCODE_CHECKED", {"valid": False, "local": True})]
            addr.pop("bad_pincode", None)
            addr["pincode"] = None
            if pin_fails >= MAX_PIN_FAILURES:
                return Decision(state=HANDOFF, lang=lang, draft=draft, pin_fails=pin_fails,
                                replies=[Reply("handoff")], attention="pincode_failures",
                                events=events + [("HANDOFF", {"reason": "pincode_failures"})])
            return Decision(state=AWAIT_INFO, lang=lang, draft=draft, pin_fails=pin_fails,
                            replies=[Reply("pin_invalid")], events=events)
        pin = addr.get("pincode")
        if pin:
            known = ctx.pin_facts.get(pin)
            if known is None:
                return Decision(state=AWAIT_INFO, lang=lang, draft=draft, pin_fails=pin_fails, need_pincode=pin)
            if not (known.get("valid") and known.get("serviceable")):
                pin_fails += 1
                addr["pincode"] = None
                events = [("PINCODE_CHECKED", {"valid": bool(known.get("valid")), "serviceable": False})]
                if pin_fails >= MAX_PIN_FAILURES:
                    return Decision(state=HANDOFF, lang=lang, draft=draft, pin_fails=pin_fails,
                                    replies=[Reply("handoff")], attention="pincode_failures",
                                    events=events + [("HANDOFF", {"reason": "pincode_failures"})])
                return Decision(state=AWAIT_INFO, lang=lang, draft=draft, pin_fails=pin_fails,
                                replies=[Reply("pin_unserviceable", {"pincode": pin})], events=events)
        missing = [f for f in ("line1", "landmark", "pincode") if not addr.get(f)]
        if missing:
            return Decision(state=AWAIT_INFO, lang=lang, draft=draft, pin_fails=pin_fails,
                            replies=[Reply("ask_address_missing", {"fields": fmt_fields(missing, lang)})])

    # ---- reattempt
    note = None
    r = draft.get("reattempt")
    if r is not None:
        if r.get("date") and not r.get("slot"):
            d = date.fromisoformat(r["date"])
            return Decision(state=AWAIT_INFO, **base, draft=draft,
                            replies=[Reply("ask_slot", {"date": fmt_date(d, lang)})])
        if r.get("slot") and not r.get("date"):
            return Decision(state=AWAIT_INFO, **base, draft=draft,
                            replies=[Reply("ask_day", {"slot": fmt_slot(r["slot"], lang), **rng})])
        if not r.get("slot") and not r.get("date"):
            return Decision(state=AWAIT_INFO, **base, draft=draft, replies=[Reply("ask_day_and_slot", rng)])
        wanted = date.fromisoformat(r["date"])
        final, note = resolve_slot_date(ctx, wanted, r["slot"])
        r["date"] = final.isoformat()

    draft["stage"] = "confirm"
    draft["note"] = note

    # ---- explicit confirm in the same message ("tomorrow evening, yes confirm"): write now, no shifting.
    if n.strong_confirm and not note and not from_confirm:
        return _commit(ctx, n, draft)
    return _propose(ctx, n, draft, pin_fails)


def _city_warning(ctx: Ctx, pin: str, lang: str) -> str:
    prefixes = CITY_PIN_PREFIX.get(ctx.city)
    if not prefixes or pin.startswith(prefixes):
        return ""
    from app.agent.templates import render
    return render("warn_pin_city", lang, pincode=pin, city=ctx.city)


def _propose(ctx: Ctx, n: NLU, draft: dict[str, Any], pin_fails: int) -> Decision:
    lang = n.lang
    addr, r = draft.get("address"), draft.get("reattempt")
    events: list[tuple[str, dict[str, Any]]] = [("PROPOSED", {"draft": _redact(draft)})]
    if addr:
        events.append(("PINCODE_CHECKED", {"valid": True, "serviceable": True}))
        warn = _city_warning(ctx, addr["pincode"], lang)
        a_params = {"line1": addr["line1"], "landmark": addr["landmark"], "pincode": addr["pincode"], "warn": warn}
    if r:
        r_params = {"date": fmt_date(date.fromisoformat(r["date"]), lang), "slot": fmt_slot(r["slot"], lang),
                    "last": fmt_date(window(ctx)[-1], lang)}

    if addr and r:
        replies = [Reply("confirm_address_and_slot", {**a_params, **r_params})]
    elif draft.get("prepaid") and r:
        replies = [Reply("confirm_prepaid_and_slot", {"amount": _money(ctx.amount), **r_params})]
    elif addr:
        replies = [Reply("confirm_address", a_params)]
    elif draft.get("prepaid"):
        replies = [Reply("confirm_prepaid", {"amount": _money(ctx.amount)})]
    elif draft.get("rto"):
        replies = [Reply("confirm_rto")]
    else:
        key = {None: "confirm_reattempt", "sunday": "confirm_reattempt_sunday", "limit": "confirm_reattempt_limit",
               "passed": "confirm_reattempt_passed"}[draft.get("note")]
        replies = [Reply(key, r_params)]
    return Decision(state=AWAIT_CONFIRM, lang=lang, draft=draft, pin_fails=pin_fails, replies=replies, events=events)


def _redact(draft: dict[str, Any]) -> dict[str, Any]:
    """Draft for the timeline: no street address (PII), only what a reviewer needs to see."""
    out: dict[str, Any] = {}
    if "address" in draft:
        out["address"] = {"pincode_set": bool(draft["address"].get("pincode"))}
    for k in ("prepaid", "rto"):
        if draft.get(k):
            out[k] = True
    if "reattempt" in draft:
        out["reattempt"] = dict(draft["reattempt"])
    return out


# --------------------------------------------------------------------------- confirm turns


def _on_confirm_turn(ctx: Ctx, n: NLU) -> Decision:
    draft = copy.deepcopy(ctx.draft) or {}
    merged = _merge_draft(ctx, n, draft)
    changed = _comparable(merged) != _comparable(draft)

    if changed:
        wanted = _requested_actions(merged)
        blocked = _guard(ctx, n, wanted, merged)
        if blocked:
            return blocked
        return _evaluate(ctx, n, merged, from_confirm=True)

    if n.no and not n.yes or (n.no and n.yes):
        return Decision(state=AWAIT_INFO, lang=n.lang, draft=None, pin_fails=ctx.pin_fails,
                        replies=[Reply("declined", _options(ctx, n.lang))], events=[("INTENT", {"intent": "declined"})])
    if n.yes or n.strong_confirm:
        return _commit(ctx, n, draft)
    # Neither yes nor no: say the proposal again instead of guessing.
    again = _propose(ctx, n, draft, ctx.pin_fails)
    again.unknown = True
    return again


def _comparable(d: dict[str, Any]) -> dict[str, Any]:
    c = copy.deepcopy(d)
    for k in ("stage", "note"):
        c.pop(k, None)
    return c


def _commit(ctx: Ctx, n: NLU, draft: dict[str, Any]) -> Decision:
    """The customer said yes: emit the writes and the success replies."""
    lang = n.lang
    actions: list[Action] = []
    replies: list[Reply] = []
    addr, r = draft.get("address"), draft.get("reattempt")
    if addr:
        actions.append(Action("address_update", {k: addr[k] for k in ("line1", "landmark", "pincode")}))
    if draft.get("prepaid"):
        actions.append(Action("prepaid"))
    if r:
        actions.append(Action("reattempt", {"date": r["date"], "slot": r["slot"]}))
    if draft.get("rto"):
        actions.append(Action("rto", {"reason": draft.get("rto_reason", "declined")}))

    both = bool(r) and (addr or draft.get("prepaid"))
    if addr:
        replies.append(Reply("address_updated" if both else "address_ok"))
    if draft.get("prepaid"):
        replies.append(Reply("prepaid_link" if both else "prepaid_ok", {"link": None}))  # runner fills the link
    if r:
        replies.append(Reply("reattempt_ok", {"date": fmt_date(date.fromisoformat(r["date"]), lang),
                                              "slot": fmt_slot(r["slot"], lang)}))
    if draft.get("rto"):
        replies.append(Reply("rto_ok"))
    return Decision(state=RESOLVED, lang=lang, draft=None, pin_fails=ctx.pin_fails, replies=replies, actions=actions,
                    events=[("CONFIRMED", {"actions": [a.type for a in actions]})])


def _rto_reason(n: NLU) -> str:
    low = n.norm
    if any(w in low for w in ("never order", "did not order", "didn't order", "not ordered", "order hi nahi",
                              "order nahi", "ऑर्डर नहीं", "ஆர்டர் செய்யவில்லை")):
        return "not_ordered"
    if any(w in low for w in ("cancel", "रद्द", "ரத்து")):
        return "cancelled"
    return "declined"


# --------------------------------------------------------------------------- write failures


def on_write_error(ctx: Ctx, action: Action, code: str | None, lang: str) -> Decision:
    """The TMS refused (4xx) or we could not confirm the write. Turn that into a safe next step."""
    rng = _range_params_for(ctx, lang)
    keep = dict(lang=lang, pin_fails=ctx.pin_fails)
    if code == "BAD_DATE":
        draft = copy.deepcopy(ctx.draft) or {}
        draft.pop("reattempt", None)
        return Decision(state=AWAIT_INFO, **keep, draft=draft or None, replies=[Reply("bad_date", rng)],
                        events=[("WRITE_REJECTED", {"action": action.type, "code": code})])
    if code in ("NOT_SERVICEABLE", "BAD_PINCODE"):
        return Decision(state=AWAIT_INFO, **keep, draft=None,
                        replies=[Reply("pin_unserviceable", {"pincode": action.params.get("pincode", "")})],
                        events=[("WRITE_REJECTED", {"action": action.type, "code": code})])
    if code == "UNKNOWN":
        return Decision(state=RESOLVED, **keep, draft=None, replies=[Reply("write_pending")],
                        attention="write_unknown", events=[("TMS_WRITE_UNKNOWN", {"action": action.type})])
    return Decision(state=HANDOFF, **keep, draft=None, replies=[Reply("write_failed")], attention="write_failed",
                    events=[("WRITE_REJECTED", {"action": action.type, "code": code})])
