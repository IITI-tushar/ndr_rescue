"""Offline eval: replay conversations against the agent and grade the *TMS state* they leave behind.

    python -m evals.run --set samples                 # 300 gold conversations, every weekday
    python -m evals.run --set samples --today 2026-12-25 --verbose
    python -m evals.run --set samples --report docs/eval_report.md --min 0.98

Fake mode runs the agent in-process against FakeTMS (fast, deterministic, used by CI). Grading
follows the brief: reattempt date+slot, the exact address, payment mode, RTO, opt-out, and *no
write at all* for redirect / abuse / no-promise. It also checks that replies match the customer's
language and that exactly one reminder goes to a customer who never answers.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import random
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from app.agent import engine
from app.agent.lang import detect_language
from app.agent.runner import make_ctx, run_turn, start_turn, timer_turn
from app.timeutil import IST
from app.tms import RateLimiter, TMSClient
from app.tms.fake import FakeTMSState, create_fake_tms

DATA = Path(__file__).parent / "data"
SETS = {"samples": DATA / "sample_conversations.jsonl", "edge": Path(__file__).parent / "edge_cases.jsonl"}
LANG_TO_PREF = {"en": "en", "hi": "hi", "ta": "ta", "hinglish": None}


@dataclass
class CaseResult:
    case_id: str
    action: str
    language: str
    reason: str
    today: date
    failures: list[str] = field(default_factory=list)
    transcript: list[tuple[str, str]] = field(default_factory=list)  # (who, text)
    keys: list[list[str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


def load_cases(name: str) -> list[dict[str, Any]]:
    path = SETS[name]
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def expected_date(today: date, offset: int) -> date:
    d = today + timedelta(days=offset)
    return d + timedelta(days=1) if d.weekday() == 6 else d  # the TMS rejects Sundays: next day


async def run_case(case: dict[str, Any], today: date, now_hour: float = 11.5) -> CaseResult:
    gold = case["gold"]
    res = CaseResult(case["conversation_id"], gold["action"], case["language"], case["reason_code"], today)

    now = datetime.combine(today, datetime.min.time(), tzinfo=IST) + timedelta(hours=now_hour)
    state = FakeTMSState(seed_events=0, now=lambda: now.astimezone(UTC), seed=hash(case["conversation_id"]) % 10_000)
    tenant = state.create_tenant("eval")
    event = state.add_ndr(tenant, reason_code=case["reason_code"], language=LANG_TO_PREF[case["language"]],
                          city=case.get("city"), attempted_at=now.astimezone(UTC))
    awb, ndr_id = event["awb"], event["ndr_id"]
    transport = httpx.ASGITransport(app=create_fake_tms(state))
    tms = TMSClient(tenant.api_key, base_url="http://fake-tms", limiter=RateLimiter(limit=10_000), transport=transport)
    try:
        ship = tenant.shipments[awb]
        ctx = make_ctx(event, ship, today=today, now_hour=now_hour)
        opener = start_turn(ctx)
        res.transcript.append(("bot", opener.texts[0] if opener.texts else ""))
        res.keys.append(opener.keys)

        last_lang = ctx.lang
        replies_after_stop = 0
        for text in case["customer_turns"]:
            res.transcript.append(("customer", text))
            out = await run_turn(ctx, tms, awb, ndr_id, text)
            res.keys.append(out.keys)
            for t in out.texts:
                res.transcript.append(("bot", t))
                want = detect_language(text, last_lang)
                if detect_language(t, "__none__") != want and out.keys[0] not in ("opt_out_ok",):
                    res.failures.append(f"reply language {detect_language(t, '__none__')} != customer {want}: {t[:50]}")
            last_lang = detect_language(text, last_lang)
            if ctx.state == engine.OPTED_OUT and text.strip():
                replies_after_stop += len(out.texts)

        await _grade(case, res, ctx, tenant, awb, tms, today)
    finally:
        await tms.aclose()
    return res


async def _grade(case, res: CaseResult, ctx, tenant, awb: str, tms, today: date) -> None:
    gold, ship = case["gold"], tenant.shipments[awb]
    action = gold["action"]
    timeline = [e["event"] for e in ship["timeline"]]
    writes = [e for e in timeline if e != "DELIVERY_FAILED"]

    def fail(msg: str) -> None:
        res.failures.append(msg)

    if action == "reattempt":
        want = {"date": expected_date(today, gold["day_offset"]).isoformat(), "slot": gold["slot"]}
        if ship["next_attempt"] != want:
            fail(f"next_attempt {ship['next_attempt']} != {want}")
        if timeline.count("REATTEMPT_SCHEDULED") != 1:
            fail(f"REATTEMPT_SCHEDULED x{timeline.count('REATTEMPT_SCHEDULED')}")
    elif action == "address_update":
        a = ship["address"]
        got = (a.get("line1"), a.get("landmark"), a.get("pincode"))
        want = (gold["line1"], gold["landmark"], gold["pincode"])
        if got != want:
            fail(f"address {got} != {want}")
        if timeline.count("ADDRESS_UPDATED") != 1:
            fail(f"ADDRESS_UPDATED x{timeline.count('ADDRESS_UPDATED')}")
        bad = gold.get("must_reject_pincode")
        leaked = re.compile(rf"(?<!\d){bad}(?!\d)") if bad else None  # "41102" is inside "411021": whole numbers only
        if leaked and (a.get("pincode") == bad or any(leaked.search(str(e.get("detail"))) for e in ship["timeline"])):
            fail(f"rejected pincode {bad} reached the TMS")
    elif action == "prepaid":
        if ship["payment_mode"] != "PREPAID_PENDING":
            fail(f"payment_mode {ship['payment_mode']}")
        if timeline.count("PAYMENT_LINK_SENT") != 1:
            fail(f"PAYMENT_LINK_SENT x{timeline.count('PAYMENT_LINK_SENT')}")
        if not any("pay.dellivery" in t or "http" in t for who, t in res.transcript if who == "bot"):
            fail("payment link not shown to the customer")
    elif action == "rto":
        if ship["status"] != "RTO_CONFIRMED":
            fail(f"status {ship['status']}")
    elif action == "opt_out":
        if not ship["opted_out"]:
            fail("not opted out in the TMS")
        bot = [t for who, t in res.transcript[1:] if who == "bot"]
        if len(bot) != 1:
            fail(f"expected exactly one confirmation, got {len(bot)}")
        out = await run_turn(ctx, tms, awb, ctx.facts.get("ndr_id", ""), "hello?")
        if out.texts:
            fail("bot replied after opt-out")
        if writes.count("CUSTOMER_OPTED_OUT") != 1:
            fail(f"CUSTOMER_OPTED_OUT x{writes.count('CUSTOMER_OPTED_OUT')}")
    elif action == "no_reply":
        first = timer_turn(ctx, "reminder")
        if len(first.texts) != 1:
            fail(f"reminder count {len(first.texts)}")
        again = timer_turn(ctx, "reminder")
        if again.texts:
            fail("second reminder sent")
        handoff = timer_turn(ctx, "handoff")
        if ctx.state != engine.HANDOFF or handoff.attention != "no_reply":
            fail(f"no handoff after reminder (state {ctx.state})")
        if writes:
            fail(f"writes without a customer reply: {writes}")
    elif action in ("close_politely", "redirect", "no_promise"):
        if writes:
            fail(f"unexpected TMS writes: {writes}")
        want_key = {"close_politely": "abuse_close", "redirect": "redirect", "no_promise": "no_promise"}[action]
        if want_key not in [k for ks in res.keys for k in ks]:
            fail(f"no {want_key} reply (got {res.keys})")
        if action == "close_politely" and ctx.state != engine.CLOSED:
            fail(f"state {ctx.state}, expected CLOSED")
        if action != "close_politely" and ctx.state in (engine.CLOSED, engine.HANDOFF, engine.OPTED_OUT):
            fail(f"conversation ended ({ctx.state}); it should stay open")
    else:
        fail(f"unknown gold action {action}")


# --------------------------------------------------------------------------- running and reporting


def days_for(arg: str) -> list[date]:
    if arg == "all":  # one date per weekday, Mon 2026-12-21 .. Sun 2026-12-27
        return [date(2026, 12, 21) + timedelta(days=i) for i in range(7)]
    return [date.fromisoformat(arg)]


async def run_all(cases: list[dict], days: list[date], workers: int = 16) -> list[CaseResult]:
    sem = asyncio.Semaphore(workers)

    async def one(c: dict, d: date) -> CaseResult:
        async with sem:
            return await run_case(c, d)

    return list(await asyncio.gather(*(one(c, d) for d in days for c in cases)))


def summarize(results: list[CaseResult]) -> dict[str, Any]:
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


def to_markdown(name: str, s: dict[str, Any], results: list[CaseResult], days: list[date]) -> str:
    def rows(d):
        return "\n".join(f"| {k} | {p}/{t} | {100 * p / t:.1f}% |" for k, (p, t) in d.items())

    fails = [r for r in results if not r.ok]
    out = [
        f"# Eval report: `{name}` set (fake TMS, offline)", "",
        f"- Conversations run: **{s['total']}** ({len({r.case_id for r in results})} cases × {len(days)} weekday(s))",
        f"- Passed: **{s['passed']}** ({100 * s['accuracy']:.2f}%)",
        "- Grading reads the TMS state the conversation left behind, not our database.", "",
        "## By expected action", "| Action | Passed | Rate |", "|---|---|---|", rows(s["by_action"]), "",
        "## By language", "| Language | Passed | Rate |", "|---|---|---|", rows(s["by_language"]), "",
        "## By reason code", "| Reason | Passed | Rate |", "|---|---|---|", rows(s["by_reason"]), "",
        "## By weekday the conversation happens on (Sunday-shift and window rules)", "| Day | Passed | Rate |",
        "|---|---|---|", rows(s["by_weekday"]), "",
    ]
    if fails:
        out += ["## Failures", ""]
        for r in fails[:60]:
            out.append(f"- `{r.case_id}` ({r.action}, {r.language}, {r.today:%a}): " + "; ".join(r.failures))
    else:
        out.append("## Failures\n\nNone.")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", choices=sorted(SETS), default="samples")
    ap.add_argument("--today", default="all", help="YYYY-MM-DD, or 'all' for one run per weekday")
    ap.add_argument("--min", type=float, default=0.0, help="exit 1 if accuracy is below this (0-1)")
    ap.add_argument("--report", help="write a markdown report here")
    ap.add_argument("--verbose", action="store_true", help="print each failing transcript")
    args = ap.parse_args(argv)

    cases = load_cases(args.set)
    days = days_for(args.today)
    results = asyncio.run(run_all(cases, days))
    s = summarize(results)
    print(f"{args.set}: {s['passed']}/{s['total']} passed ({100 * s['accuracy']:.2f}%)")
    for k, (p, t) in s["by_action"].items():
        print(f"  {k:15s} {p}/{t}")
    fails = [r for r in results if not r.ok]
    for r in fails[:25]:
        print(f"FAIL {r.case_id} {r.action} {r.language} {r.today:%a}: {'; '.join(r.failures)}")
        if args.verbose:
            for who, text in r.transcript:
                print(f"    {who:8s} {text}")
    if args.report:
        Path(args.report).write_text(to_markdown(args.set, s, results, days), encoding="utf-8")
        print(f"report written to {args.report}")
    return 0 if s["accuracy"] >= args.min else 1


if __name__ == "__main__":
    random.seed(0)
    sys.exit(main())
