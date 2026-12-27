"""Demo chats and simulated customers."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from conftest import Desk

from app.api.ops import WEB
from app.services.demo import CUSTOMERS, SAMPLES
from app.services.scheduler import run_due_timers


async def start(desk: Desk, reason: str = "CUSTOMER_NOT_REACHABLE", language: str = "en") -> dict:
    r = await desk.http.post("/api/ops/demo/chats", json={"reason": reason, "language": language})
    assert r.status_code == 200, r.text
    return r.json()


async def say(desk: Desk, chat: dict, text: str) -> list[dict]:
    r = await desk.http.post(f"/api{chat['chat_url']}/messages", json={"text": text})
    assert r.status_code == 200, r.text
    return r.json()["messages"]


async def labels(desk: Desk) -> dict[str, str]:
    return {t["label"]: t["id"] for t in (await desk.http.get("/api/ops/filters")).json()["tenants"]}


@pytest.mark.parametrize("path", ["/demo", "/console/metrics"])
async def test_the_pages_need_a_login_and_come_back_after_it(d: Desk, path: str):
    r = await d.http.get(path)
    assert r.status_code == 303 and r.headers["location"] == f"/console/login?next={path}"
    assert f'"{path}"' in (WEB / "static" / "login.js").read_text()
    await d.login()
    r = await d.http.get(path)
    assert r.status_code == 200 and "script-src 'self'" in r.headers["content-security-policy"]
    assert ("frame-src 'self'" in r.headers["content-security-policy"]) == (path == "/demo")


@pytest.mark.parametrize("language", CUSTOMERS)
async def test_a_demo_chat_speaks_the_language_asked_for(desk: Desk, language: str):
    chat = await start(desk, language=language)
    body = (await desk.http.get(f"/api/ops/conversations/{chat['id']}")).json()
    assert body["language"] == language and len(body["messages"]) == 1 and body["mark"] == "demo"


async def test_the_demo_works_end_to_end_away_from_the_live_account(desk: Desk):
    await desk.ingestor.cycle()
    chat = await start(desk)
    await say(desk, chat, "tomorrow evening")
    assert "24 Dec" in (await say(desk, chat, "yes"))[-1]["text"]
    accounts = await labels(desk)
    assert accounts["Demo chats"] == chat["tenant"]
    m = (await desk.http.get("/api/ops/metrics", params={"tenant": chat["tenant"]})).json()
    assert (m["contacted"], m["rescued"]) == (1, 1)
    assert (await desk.http.get("/api/ops/metrics")).json()["failed"] == 0
    assert desk.tenant.events == []


async def test_one_stop_does_not_silence_the_next_demo(desk: Desk):
    """The sandbox gives every NDR it creates the same phone number."""
    first = await start(desk)
    account = next(t for t in desk.fake.tenants.values() if t is not desk.tenant)
    original = desk.fake.add_ndr

    def same_phone(tenant, **kw):
        event = original(tenant, **kw)
        event["customer"]["phone"] = account.events[0]["customer"]["phone"]
        return event

    desk.fake.add_ndr = same_phone
    assert (await say(desk, first, "STOP"))[-1]["from"] == "bot"
    second = await start(desk)
    assert len(desk.fake.tenants) == 2  # the account is reused
    r = await desk.http.post(f"/api/ops/conversations/{second['id']}/case", json={"do": "take_over"})
    assert r.status_code == 200  # the desk is not blocked either
    r = await desk.http.post(f"/api/ops/conversations/{first['id']}/case", json={"do": "take_over"})
    assert r.status_code == 409  # but whoever said STOP stays opted out


async def test_skipping_the_wait_reminds_once_calls_once_then_hands_over(desk: Desk):
    chat = await start(desk)
    results = [(await desk.http.post(f"/api/ops/demo/chats/{chat['id']}/silence")).json()["result"] for _ in range(4)]
    assert results == ["reminder", "call", "handoff", "nothing"]
    body = (await desk.http.get(f"/api/ops/conversations/{chat['id']}")).json()
    assert body["state"] == "HANDOFF" and body["attention_reason"] == "no_reply" and len(body["messages"]) == 2
    booked = await start(desk)
    await say(desk, booked, "tomorrow evening")
    await say(desk, booked, "yes")
    assert (await desk.http.post(f"/api/ops/demo/chats/{booked['id']}/silence")).json()["result"] == "nothing"


async def test_nobody_can_hurry_a_real_customer(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    row = await desk.row(awb)
    assert (await desk.http.post(f"/api/ops/demo/chats/{row['id']}/silence")).status_code == 404
    assert (await desk.row(awb))["state"] == "AWAIT_INFO"


async def test_a_dead_sandbox_is_reported(desk: Desk):
    await start(desk)
    desk.fake.error_rate = 1.0
    r = await desk.http.post("/api/ops/demo/chats", json={"reason": "ADDRESS_ISSUE", "language": "en"})
    assert r.status_code == 502 and "sandbox" in r.json()["detail"]["message"]
    assert (await desk.http.post("/api/ops/demo/chats", json={"reason": "X", "language": "en"})).status_code == 422


async def test_simulated_customers_end_as_the_samples_say(desk: Desk):
    await desk.ingestor.cycle()
    demo = desk.app.state.demo
    cases = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines()][:40]
    demo.rng.sample = lambda lines, n: [json.dumps(c) for c in cases]

    async def never(*_, **__):
        raise AssertionError("a simulated customer used the language model")

    desk.svc.llm = type("LLM", (), {"classify": never, "aclose": lambda self: _done()})()
    r = await desk.http.post("/api/ops/demo/simulation", json={"customers": 40})
    assert r.status_code == 200 and r.json()["running"]
    assert (await desk.http.post("/api/ops/demo/simulation", json={"customers": 1})).status_code == 409
    await demo.settle()
    desk.svc.llm = None
    assert (await desk.http.get("/api/ops/demo")).json() == {"running": False, "total": 40, "done": 40, "failed": 0}

    gold = [c["gold"]["action"] for c in cases]
    tenant = (await labels(desk))["Simulated customers"]
    m = (await desk.http.get("/api/ops/metrics", params={"tenant": tenant})).json()
    count = {k: gold.count(k) for k in set(gold)}
    assert m["contacted"] == 40
    assert m["rescued"] == sum(count.get(k, 0) for k in ("reattempt", "address_update", "prepaid"))
    assert m["endings"]["returned"] == count["rto"] and m["endings"]["opted_out"] == count["opt_out"]
    assert m["endings"]["closed"] == count["close_politely"]
    assert m["endings"]["with_desk"] == sum(count.get(k, 0) for k in ("no_reply", "redirect", "no_promise"))
    assert (await desk.list())["all"] == 0  # the live account never sees them
    desk.now += timedelta(days=1)
    assert await run_due_timers(desk.svc) is None  # and no timer writes to them


async def _done():
    return None


async def test_the_simulation_gives_up_when_the_tms_is_down(desk: Desk):
    demo = desk.app.state.demo
    await demo._account("simulated customers")
    desk.fake.error_rate = 1.0
    assert demo.simulate(20)
    await demo.settle()
    assert demo.simulation == {"running": False, "total": 20, "done": 0, "failed": 3}
