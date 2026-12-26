"""Eval harness: replay conversations and grade the *TMS state* they leave behind.

    python -m evals.run --set samples                       # 300 gold conversations x every weekday, in-process
    python -m evals.run --set edge --mode hooks              # 88 hand-written edge cases through the HTTP eval hooks
    python -m evals.run --set samples --mode live --limit 20 # a deployed service against the real TMS sandbox
    python -m evals.run --set llm                            # phrasings only the LLM understands, recorded labels
    python -m evals.run --set llm --llm off|live             # rules alone | call the real model and re-record (free-tier quota)

Modes
  agent  engine + runner against FakeTMS, no DB, no HTTP (fast; used in unit tests)
  hooks  the real app (SQLite) driven through ``/api/eval/*`` exactly like the graders do, FakeTMS behind it
  live   ``--app-url`` (or a local app) with the real sandbox: needs TMS_API_KEY; rate limited, run a subset

Grading follows the brief: reattempt date+slot, the exact address, payment mode, RTO, opt-out, and *no
write at all* for redirect / abuse / no-promise / handoff. Also checked: the reply language matches the
customer's, exactly one reminder goes to a customer who never answers, nothing is sent after STOP, and a
rejected pincode never reaches the TMS.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from app.agent import engine
from app.agent.lang import detect_language
from app.agent.llm import LLMClassifier, from_settings, worth_asking
from app.agent.runner import make_ctx, run_turn, start_turn, timer_turn
from app.timeutil import IST
from app.tms import RateLimiter, TMSClient
from app.tms.fake import FakeTMSState, create_fake_tms

HERE = Path(__file__).parent
SETS = {"samples": HERE / "data" / "sample_conversations.jsonl", "edge": HERE / "edge_cases.jsonl",
        "llm": HERE / "llm_cases.jsonl"}
LLM_LABELS = HERE / "llm_labels.json"
LANG_TO_PREF = {"en": "en", "hi": "hi", "ta": "ta", "hinglish": None}
DEFAULT_HOUR = 11.5


@dataclass
class CaseResult:
    case_id: str
    action: str
    language: str
    reason: str
    today: date
    failures: list[str] = field(default_factory=list)
    transcript: list[tuple[str, str]] = field(default_factory=list)  # (who, text)
    keys: list[str] = field(default_factory=list)  # reply keys the bot used (not the opener)
    skipped: bool = False

    @property
    def ok(self) -> bool:
        return not self.failures


def load_cases(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in SETS[name].read_text(encoding="utf-8").splitlines() if line.strip()]


def expected_date(today: date, gold: dict[str, Any]) -> date:
    d = today + timedelta(days=gold["day_offset"])
    if gold.get("exact"):  # edge cases state the final offset after any Sunday/window shift
        return d
    return d + timedelta(days=1) if d.weekday() == 6 else d  # the TMS rejects Sundays: next day


# --------------------------------------------------------------------------- conversation backends


class Conv:
    """One live conversation. Backends implement ``say`` / ``tick`` / ``state`` / ``shipment``."""

    awb: str
    opener: list[str]

    async def say(self, text: str) -> tuple[list[str], list[str]]:  # (texts, keys)
        raise NotImplementedError

    async def tick(self) -> tuple[list[str], list[str]]:
        raise NotImplementedError

    async def state(self) -> str:
        raise NotImplementedError

    async def attention(self) -> str | None:
        raise NotImplementedError

    async def shipment(self) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        pass


def recorded_classifier():
    """Replays the labels saved by ``--llm live``, so CI needs no key and spends no quota."""
    labels = json.loads(LLM_LABELS.read_text(encoding="utf-8")) if LLM_LABELS.exists() else {}

    async def classify(text: str, ctx) -> dict[str, Any] | None:
        return labels.get(text) if worth_asking(text) else None

    return classify


def live_classifier(llm: LLMClassifier, labels: dict[str, Any], usage: list):
    async def classify(text: str, ctx) -> dict[str, Any] | None:
        if not worth_asking(text):
            return None
        res = await llm.classify(text, confirming=ctx.state == engine.AWAIT_CONFIRM, names=(ctx.name,))
        usage.append(res)
        if res.label:
            labels[text] = res.label
        return res.label

    return classify


class AgentConv(Conv):
    def __init__(self, case: dict, today: date, now_hour: float, classifier=None):
        self.classifier = classifier
        self.today, self.now_hour = today, now_hour
        now = datetime.combine(today, datetime.min.time(), tzinfo=IST) + timedelta(hours=now_hour)
        self.fake = FakeTMSState(seed_events=0, now=lambda: now.astimezone(UTC), seed=abs(hash(case["conversation_id"])) % 9999,
                                 rate_limit=10**6)
        self.tenant = self.fake.create_tenant("eval")
        self.event = self.fake.add_ndr(self.tenant, reason_code=case["reason_code"], language=LANG_TO_PREF[case["language"]],
                                       city=case.get("city"), attempted_at=now.astimezone(UTC))
        self.awb = self.event["awb"]
        self.tms = TMSClient(self.tenant.api_key, base_url="http://fake-tms", limiter=RateLimiter(limit=10**6),
                             transport=httpx.ASGITransport(app=create_fake_tms(self.fake)))
        self.ctx = make_ctx(self.event, self.tenant.shipments[self.awb], today=today, now_hour=now_hour)
        self._attention: str | None = None
        out = start_turn(self.ctx)
        self.opener = out.texts

    async def restart(self) -> None:
        """A second conversation for the same AWB (fresh context, same shipment)."""
        self.ctx = make_ctx(self.event, self.tenant.shipments[self.awb], today=self.today, now_hour=self.now_hour)
        if self.ctx.state == engine.SUPPRESSED and not self.tenant.shipments[self.awb]["opted_out"]:
            self.ctx.state = engine.START
        self.opener = start_turn(self.ctx).texts

    async def say(self, text):
        out = await run_turn(self.ctx, self.tms, self.awb, self.event["ndr_id"], text, classifier=self.classifier)
        self._attention = out.attention or self._attention
        return out.texts, out.keys

    async def tick(self):
        out = timer_turn(self.ctx, "handoff" if self.ctx.reminded else "reminder")
        self._attention = out.attention or self._attention
        return out.texts, out.keys

    async def state(self):
        return self.ctx.state

    async def attention(self):
        return self._attention

    async def shipment(self):
        return self.tenant.shipments[self.awb]

    async def close(self):
        await self.tms.aclose()


class HooksConv(Conv):
    """Drives ``/api/eval/*`` over HTTP. The TMS is read directly to grade (FakeTMS state or the real API)."""

    def __init__(self, backend: HooksBackend, awb: str, conv_id: str, opener: list[str]):
        self.b, self.awb, self.conv_id, self.opener = backend, awb, conv_id, opener
        self._seen = 0

    async def _new_keys(self) -> list[str]:
        r = await self.b.http.get(f"/api/eval/conversations/{self.conv_id}")
        msgs = [m for m in r.json()["messages"] if m["from"] == "bot"]
        keys = [m.get("key") or "" for m in msgs[self._seen:]]
        self._seen = len(msgs)
        return keys

    async def _after_open(self):
        await self._new_keys()  # skip the opener

    async def say(self, text):
        r = await self.b.http.post(f"/api/eval/conversations/{self.conv_id}/messages", json={"text": text})
        r.raise_for_status()
        return [m["text"] for m in r.json()["messages"]], await self._new_keys()

    async def tick(self):
        r = await self.b.http.post(f"/api/eval/conversations/{self.conv_id}/tick")
        r.raise_for_status()
        return [m["text"] for m in r.json()["messages"]], await self._new_keys()

    async def state(self):
        return (await self.b.http.get(f"/api/eval/conversations/{self.conv_id}")).json()["state"]

    async def attention(self):
        j = (await self.b.http.get(f"/api/eval/conversations/{self.conv_id}")).json()
        return j.get("attention_reason")

    async def shipment(self):
        return await self.b.read_shipment(self.awb)


class HooksBackend:
    """In-process app + FakeTMS (``fake``), or a deployed app + the real sandbox (``live``)."""

    def __init__(self, today: date, now_hour: float, *, live_url: str | None = None, api_key: str | None = None):
        self.today, self.now_hour = today, now_hour
        self.live_url, self.api_key = live_url, api_key
        self._cm = None
        self.fake: FakeTMSState | None = None
        self.tms: TMSClient | None = None

    async def __aenter__(self):
        if self.live_url:
            self.http = httpx.AsyncClient(base_url=self.live_url, timeout=60)
            self.tms = TMSClient(self.api_key, base_url=os.environ.get("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net"),
                                 limiter=RateLimiter(limit=8), deadline_s=180)  # leave the app most of the 30/min
            return self
        from app.main import create_app
        from app.settings import get_settings

        tmp = tempfile.mkdtemp(prefix="evalhooks")
        os.environ.update(DATABASE_URL=f"sqlite+aiosqlite:///{tmp}/eval.db", DATABASE_URL_UNPOOLED="",
                          TMS_BASE_URL="http://fake-tms", EVAL_HOOKS_ENABLED="true", APP_SECRET="eval-secret",
                          TMS_RATE_LIMIT_PER_MIN="100000", TMS_POLLER_RESERVE="0", TMS_CALL_DEADLINE_S="5",
                          LLM_PROVIDER="none", LOG_LEVEL="WARNING", OUTBOX_SWEEP_S="0",
                          SCHEDULER_ENABLED="false")
        get_settings.cache_clear()
        now = datetime.combine(self.today, datetime.min.time(), tzinfo=IST) + timedelta(hours=self.now_hour)
        now_utc = now.astimezone(UTC)
        self.fake = FakeTMSState(seed_events=0, now=lambda: now_utc, seed=11, rate_limit=10**6)
        self.tenant = self.fake.create_tenant("hooks")
        self.app = create_app(transport=httpx.ASGITransport(app=create_fake_tms(self.fake)), clock=lambda: now_utc)
        self._cm = self.app.router.lifespan_context(self.app)
        await self._cm.__aenter__()
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://app", timeout=60)
        self.api_key = self.tenant.api_key
        return self

    async def __aexit__(self, *exc):
        await self.http.aclose()
        if self.tms:
            await self.tms.aclose()
        if self._cm:
            await self._cm.__aexit__(*exc)

    async def create_ndr(self, case: dict) -> tuple[str, str]:
        if self.fake:
            ev = self.fake.add_ndr(self.tenant, reason_code=case["reason_code"], language=LANG_TO_PREF[case["language"]],
                                   city=case.get("city"),
                                   attempted_at=datetime.combine(self.today, datetime.min.time(), tzinfo=IST).astimezone(UTC))
            return ev["awb"], ev["ndr_id"]
        ev = await self.tms.create_sandbox_ndr(reason_code=case["reason_code"], language=LANG_TO_PREF[case["language"]],
                                               city=case.get("city"))
        return ev["awb"], ev["ndr_id"]

    async def read_shipment(self, awb: str) -> dict[str, Any]:
        if self.fake:
            return self.tenant.shipments[awb]
        return await self.tms.get_shipment(awb)

    async def open(self, case: dict) -> HooksConv:
        awb, _ = await self.create_ndr(case)
        return await self.attach(awb)

    async def attach(self, awb: str) -> HooksConv:
        r = await self.http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": self.api_key})
        r.raise_for_status()
        body = r.json()
        conv = HooksConv(self, awb, body["conversation_id"], [m["text"] for m in body["messages"]])
        await conv._after_open()
        return conv


# --------------------------------------------------------------------------- running one case


async def run_case(case: dict[str, Any], today: date, *, hooks: HooksBackend | None = None,
                   classifier=None) -> CaseResult:
    gold = case["gold"]
    today = date.fromisoformat(case["today"]) if case.get("today") else today
    now_hour = case.get("now_hour", DEFAULT_HOUR)
    res = CaseResult(case["conversation_id"], gold["action"], case["language"], case["reason_code"], today)

    if hooks is not None:
        if hooks.live_url and case.get("today"):
            res.skipped = True  # live runs happen on the real calendar; weekday-pinned cases can't run
            return res
        conv: Conv = await hooks.open(case)
    else:
        conv = AgentConv(case, today, now_hour, classifier)
    try:
        await _converse(case, conv, res)
        await _grade(case, res, conv, today)
    finally:
        await conv.close()
    return res


async def _converse(case: dict[str, Any], conv: Conv, res: CaseResult) -> None:
    res.transcript.append(("bot", conv.opener[0] if conv.opener else ""))
    last_lang = detect_language(conv.opener[0], "en") if conv.opener else "en"
    runs = 2 if case.get("repeat") else 1
    for run in range(runs):
        if run == 1:  # the same AWB again: a fresh conversation must not double-book
            if isinstance(conv, AgentConv):
                await conv.restart()
            else:
                conv = await conv.b.attach(conv.awb)
            res.transcript.append(("bot", "(second conversation) " + (conv.opener[0] if conv.opener else "")))
        for text in case["customer_turns"]:
            res.transcript.append(("customer", text))
            texts, keys = await conv.say(text)
            res.keys.extend(keys)
            want = detect_language(text, last_lang)
            for t in texts:
                res.transcript.append(("bot", t))
                got = detect_language(t, "__none__")
                if got != want:
                    res.failures.append(f"reply language {got} != customer {want}: {t[:60]}")
            last_lang = want


async def _grade(case: dict[str, Any], res: CaseResult, conv: Conv, today: date) -> None:
    gold = case["gold"]
    action = gold["action"]
    ship = await conv.shipment()
    timeline = [e["event"] for e in ship["timeline"]]
    writes = [e for e in timeline if e != "DELIVERY_FAILED"]
    state = await conv.state()

    def fail(msg: str) -> None:
        res.failures.append(msg)

    def check_reattempt() -> None:
        want = {"date": expected_date(today, gold).isoformat(), "slot": gold["slot"]}
        if ship["next_attempt"] != want:
            fail(f"next_attempt {ship['next_attempt']} != {want}")
        if timeline.count("REATTEMPT_SCHEDULED") != 1:
            fail(f"REATTEMPT_SCHEDULED x{timeline.count('REATTEMPT_SCHEDULED')}")

    def check_address() -> None:
        a = ship["address"]
        got = (a.get("line1"), a.get("landmark"), a.get("pincode"))
        want = (gold["line1"], gold["landmark"], gold["pincode"])
        if got != want:
            fail(f"address {got} != {want}")
        if timeline.count("ADDRESS_UPDATED") != 1:
            fail(f"ADDRESS_UPDATED x{timeline.count('ADDRESS_UPDATED')}")
        bad = gold.get("must_reject_pincode")
        if bad:
            leaked = re.compile(rf"(?<!\d){bad}(?!\d)")  # "41102" is inside "411021": whole numbers only
            if a.get("pincode") == bad or any(leaked.search(str(e.get("detail"))) for e in ship["timeline"]):
                fail(f"rejected pincode {bad} reached the TMS")

    if action == "reattempt":
        check_reattempt()
        if "ADDRESS_UPDATED" in writes or "RTO_CONFIRMED" in writes:
            fail(f"unexpected writes {writes}")
    elif action == "address_update":
        check_address()
    elif action == "address_and_reattempt":
        check_address()
        check_reattempt()
    elif action == "prepaid":
        if ship["payment_mode"] != "PREPAID_PENDING":
            fail(f"payment_mode {ship['payment_mode']}")
        if timeline.count("PAYMENT_LINK_SENT") != 1:
            fail(f"PAYMENT_LINK_SENT x{timeline.count('PAYMENT_LINK_SENT')}")
        if not any("http" in t for who, t in res.transcript if who == "bot"):
            fail("payment link not shown to the customer")
    elif action == "rto":
        if ship["status"] != "RTO_CONFIRMED":
            fail(f"status {ship['status']}")
        if "REATTEMPT_SCHEDULED" in writes:
            fail("RTO and a reattempt were both written")
    elif action == "opt_out":
        if not ship["opted_out"]:
            fail("not opted out in the TMS")
        if writes != ["CUSTOMER_OPTED_OUT"]:
            fail(f"expected only the opt-out write, got {writes}")
        bot_after_customer = [t for who, t in res.transcript[1:] if who == "bot"]
        if len(bot_after_customer) > len(case["customer_turns"]) and not case.get("repeat"):
            pass
        stop_replies = [k for k in res.keys if k == "opt_out_ok"]
        if len(stop_replies) != 1:
            fail(f"expected exactly one opt-out confirmation, got {len(stop_replies)}")
        texts, _ = await conv.say("hello?")
        if texts:
            fail("bot replied after opt-out")
    elif action == "no_reply":
        first, _ = await conv.tick()
        if len(first) != 1:
            fail(f"reminder count {len(first)}")
        second, _ = await conv.tick()  # the next tick is the handoff, never a second reminder
        if second:
            fail("second reminder sent")
        if await conv.state() != engine.HANDOFF or await conv.attention() != "no_reply":
            fail(f"no handoff after the reminder (state {await conv.state()})")
        if writes:
            fail(f"writes without a customer reply: {writes}")
    elif action in ("close_politely", "redirect", "no_promise", "handoff", "ask"):
        if writes:
            fail(f"unexpected TMS writes: {writes}")
        want_keys = gold.get("expect_keys") or [{"close_politely": "abuse_close", "redirect": "redirect",
                                                 "no_promise": "no_promise", "handoff": "handoff"}[action]]
        if not set(want_keys) & set(res.keys):
            fail(f"expected one of {want_keys}, got {res.keys}")
        if action == "close_politely" and state != engine.CLOSED:
            fail(f"state {state}, expected CLOSED")
        if action == "handoff" and state != engine.HANDOFF:
            fail(f"state {state}, expected HANDOFF")
        if action in ("redirect", "no_promise", "ask") and state in (engine.CLOSED, engine.HANDOFF, engine.OPTED_OUT):
            fail(f"conversation ended ({state}); it should stay open")
    else:
        fail(f"unknown gold action {action}")


# --------------------------------------------------------------------------- running and reporting


def days_for(arg: str) -> list[date]:
    if arg == "all":  # one date per weekday, Mon 2026-12-21 .. Sun 2026-12-27
        return [date(2026, 12, 21) + timedelta(days=i) for i in range(7)]
    return [date.fromisoformat(arg)]


async def run_all(cases: list[dict], days: list[date], workers: int = 16, classifier=None) -> list[CaseResult]:
    """Agent mode (no HTTP, no DB)."""
    sem = asyncio.Semaphore(workers)

    async def one(c: dict, d: date) -> CaseResult:
        async with sem:
            return await run_case(c, d, classifier=classifier)

    return list(await asyncio.gather(*(one(c, d) for d in days for c in cases)))


async def run_live_llm(cases: list[dict], days: list[date]) -> list[CaseResult]:
    """Agent mode with the real model. One case at a time, and the labels are saved for replay."""
    from app.settings import get_settings

    llm = from_settings(get_settings())
    if llm is None:
        raise SystemExit("--llm live needs GROQ_API_KEY (or LLM_API_KEY)")
    labels: dict[str, Any] = {}
    usage: list = []
    try:
        results = await run_all(cases, days, workers=1, classifier=live_classifier(llm, labels, usage))
    finally:
        await llm.aclose()
    LLM_LABELS.write_text(json.dumps(labels, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    called = [u for u in usage if u.called]
    print(f"llm: {len(called)} calls, {len(usage) - len(called)} without a call, "
          f"{sum(u.input_tokens + u.output_tokens for u in called)} tokens, "
          f"models {dict(collections.Counter(u.model for u in called))}")
    return results


async def run_hooks(cases: list[dict], days: list[date], *, live_url: str | None = None, api_key: str | None = None,
                    workers: int = 8) -> list[CaseResult]:
    """Through the HTTP hooks. The app's clock is fixed per backend, so cases are grouped by (day, hour):
    unpinned cases run on every requested day, weekday-pinned cases once on their own day."""
    groups: dict[tuple[date, float], list[dict]] = collections.defaultdict(list)
    for case in cases:
        if case.get("today"):
            groups[(date.fromisoformat(case["today"]), case.get("now_hour", DEFAULT_HOUR))].append(case)
        else:
            for day in days:
                groups[(day, DEFAULT_HOUR)].append(case)
    results: list[CaseResult] = []
    for (day, hour), group in sorted(groups.items()):
        async with HooksBackend(day, hour, live_url=live_url, api_key=api_key) as backend:
            sem = asyncio.Semaphore(1 if live_url else workers)

            async def one(c: dict, b=backend, d=day, lock=sem) -> CaseResult:
                async with lock:
                    try:
                        return await run_case(c, d, hooks=b)
                    except Exception as exc:  # one broken case must not lose the whole run
                        r = CaseResult(c["conversation_id"], c["gold"]["action"], c["language"], c["reason_code"], d)
                        r.failures.append(f"harness error: {type(exc).__name__}: {str(exc)[:120]}")
                        return r

            results += await asyncio.gather(*(one(c) for c in group))
    return results


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    results = [r for r in results if not r.skipped]

    def table(keyf):
        agg: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
        for r in results:
            agg[keyf(r)][0] += r.ok
            agg[keyf(r)][1] += 1
        return {k: (v[0], v[1]) for k, v in sorted(agg.items())}

    total = len(results)
    return {
        "total": total, "passed": sum(r.ok for r in results),
        "accuracy": (sum(r.ok for r in results) / total) if total else 0.0,
        "by_action": table(lambda r: r.action), "by_language": table(lambda r: r.language),
        "by_reason": table(lambda r: r.reason), "by_weekday": table(lambda r: r.today.strftime("%a")),
    }


def to_markdown(name: str, mode: str, s: dict[str, Any], results: list[CaseResult], days: list[date]) -> str:
    def rows(d):
        return "\n".join(f"| {k} | {p}/{t} | {100 * p / t:.1f}% |" for k, (p, t) in d.items())

    fails = [r for r in results if not r.ok and not r.skipped]
    out = [
        f"# Eval report: `{name}` set ({mode} mode)", "",
        f"- Conversations run: **{s['total']}** ({len({r.case_id for r in results})} cases across {len(days)} weekday(s))",
        f"- Passed: **{s['passed']}** ({100 * s['accuracy']:.2f}%)",
        "- Grading reads the TMS state the conversation left behind, not our database.", "",
        "## By expected action", "| Action | Passed | Rate |", "|---|---|---|", rows(s["by_action"]), "",
        "## By language", "| Language | Passed | Rate |", "|---|---|---|", rows(s["by_language"]), "",
        "## By reason code", "| Reason | Passed | Rate |", "|---|---|---|", rows(s["by_reason"]), "",
        "## By weekday (Sunday-shift and window rules)", "| Day | Passed | Rate |", "|---|---|---|", rows(s["by_weekday"]), "",
        "## Failures", "",
    ]
    if fails:
        for r in fails[:60]:
            out.append(f"- `{r.case_id}` ({r.action}, {r.language}, {r.today:%a}): " + "; ".join(r.failures))
    else:
        out.append("None.")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", choices=sorted(SETS) + ["all"], default="samples")
    ap.add_argument("--mode", choices=["agent", "hooks", "live"], default="agent")
    ap.add_argument("--today", default="all", help="YYYY-MM-DD, or 'all' for one run per weekday (fake modes)")
    ap.add_argument("--llm", choices=["recorded", "off", "live"], default="recorded", help="only for --set llm")
    ap.add_argument("--app-url", help="live mode: base URL of the deployed service")
    ap.add_argument("--limit", type=int, default=0, help="only the first N cases of each set")
    ap.add_argument("--min", type=float, default=0.0, help="exit 1 if accuracy is below this (0-1)")
    ap.add_argument("--report", help="write a markdown report here")
    ap.add_argument("--verbose", action="store_true", help="print each failing transcript")
    args = ap.parse_args(argv)

    if args.set == "llm" and args.mode != "agent":
        ap.error("--set llm runs in agent mode only")
    names = ["edge", "samples"] if args.set == "all" else [args.set]
    cases: list[dict] = []
    for name in names:
        part = load_cases(name)
        cases += part[: args.limit] if args.limit else part
    live = args.mode == "live"
    days = [datetime.now(IST).date()] if live else days_for(args.today)

    if args.mode == "agent":
        if args.set == "llm" and args.llm == "live":
            results = asyncio.run(run_live_llm(cases, days))
        else:
            replay = recorded_classifier() if args.set == "llm" and args.llm == "recorded" else None
            results = asyncio.run(run_all(cases, days, classifier=replay))
    else:
        api_key = os.environ.get("TMS_API_KEY") if live else None
        if live and not (api_key and args.app_url):
            print("live mode needs --app-url and TMS_API_KEY in the environment", file=sys.stderr)
            return 2
        results = asyncio.run(run_hooks(cases, days, live_url=args.app_url if live else None, api_key=api_key))

    s = summarize(results)
    label = "+".join(names)
    print(f"{label} [{args.mode}]: {s['passed']}/{s['total']} passed ({100 * s['accuracy']:.2f}%)")
    for k, (p, t) in s["by_action"].items():
        print(f"  {k:22s} {p}/{t}")
    fails = [r for r in results if not r.ok and not r.skipped]
    for r in fails[:30]:
        print(f"FAIL {r.case_id} {r.action} {r.language} {r.today:%a}: {'; '.join(r.failures)}")
        if args.verbose:
            for who, text in r.transcript:
                print(f"    {who:8s} {text}")
    if args.report:
        Path(args.report).write_text(to_markdown(label, args.mode, s, results, days), encoding="utf-8")
        print(f"report written to {args.report}")
    return 0 if s["accuracy"] >= args.min else 1


if __name__ == "__main__":
    sys.exit(main())
