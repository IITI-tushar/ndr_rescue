"""LLM fallback: strict schema, masked input, failures are "no opinion", label only steers the engine."""

import json
import re
from datetime import date

import httpx
import pytest
import sqlalchemy as sa

from app import db
from app.agent import engine
from app.agent.engine import Ctx
from app.agent.llm import INTENTS, LLMClassifier, apply_label, expand, from_settings, validate, worth_asking
from app.agent.nlu import parse
from app.agent.runner import run_turn
from app.settings import Settings
from evals.run import load_cases, recorded_classifier, run_all, summarize
from tests.test_eval_hooks import Env, env  # noqa: F401  (fixture)

WED = date(2026, 12, 23)


def openai_transport(content, status=200, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        if status != 200:
            return httpx.Response(status, json={"error": "x"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                         "usage": {"prompt_tokens": 400, "completion_tokens": 20}})
    return httpx.MockTransport(handler)


def classifier(transport, **kw):
    return LLMClassifier(provider="openai", api_key="sk-test", model="m", transport=transport, **kw)


@pytest.mark.parametrize("raw,ok", [
    ({"intent": "reattempt", "day": "tomorrow", "slot": "evening", "confidence": 0.9}, True),
    ({"intent": "prepaid", "day": None, "slot": None, "confidence": 1}, True),
    ({"intent": "give_discount", "day": None, "slot": None, "confidence": 0.9}, False),
    ({"intent": "reattempt", "day": "next year", "slot": None, "confidence": 0.9}, False),
    ({"intent": "reattempt", "day": None, "slot": "night", "confidence": 0.9}, False),
    ({"intent": "reattempt", "day": None, "slot": None, "confidence": "high"}, False),
    ({"intent": "reattempt", "day": None, "slot": None, "confidence": 3}, False),
    (["reattempt"], False),
])
def test_validate_is_strict(raw, ok):
    assert (validate(raw) is not None) == ok


async def test_prompt_is_masked_and_cost_is_measured():
    seen: list = []
    c = classifier(openai_transport('{"intent":"reattempt","day":"tomorrow","slot":"evening","confidence":0.9}', seen=seen),
                   usd_per_m_in=0.10, usd_per_m_out=0.50, inr_per_usd=85)
    res = await c.classify("Kavya here, 9167021521, flat 302 pin 411021, come whenever", names=("Kavya Sharma",))
    sent = json.dumps(seen[0], ensure_ascii=False)
    assert "Kavya" not in sent and not re.search(r"\d{4,}", sent) and "302" not in sent
    assert res.ok and res.label["intent"] == "reattempt"
    assert res.cost_inr == pytest.approx((400 * 0.10 + 20 * 0.50) / 1e6 * 85)
    await c.aclose()


@pytest.mark.parametrize("transport", [
    openai_transport("not json"),
    openai_transport('{"intent":"refund_now"}'),
    openai_transport("", status=500),
    httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow"))),
])
async def test_failures_mean_no_opinion(transport):
    c = classifier(transport)
    res = await c.classify("??")
    assert res.label is None and not res.ok
    await c.aclose()


async def test_anthropic_format_is_parsed():
    def handler(request):
        assert request.headers["x-api-key"] == "sk-ant"
        return httpx.Response(200, json={"content": [{"type": "text", "text": '{"intent":"rto","day":null,"slot":null,'
                                                                              '"confidence":0.8}'}],
                                         "usage": {"input_tokens": 300, "output_tokens": 15}})
    c = LLMClassifier(provider="anthropic", api_key="sk-ant", model="claude-haiku-5-5",
                      transport=httpx.MockTransport(handler))
    res = await c.classify("le jao isko")
    assert res.label["intent"] == "rto" and res.input_tokens == 300
    await c.aclose()


def test_low_confidence_or_unknown_labels_are_ignored():
    n = parse("hmm", WED)
    assert apply_label(n, {"intent": "reattempt", "day": "tomorrow", "slot": "evening", "confidence": 0.5}, WED) is None
    assert apply_label(n, {"intent": "unknown", "day": None, "slot": None, "confidence": 0.99}, WED) is None


def test_label_steers_the_engine_but_never_skips_the_confirmation():
    ctx = Ctx(reason="CUSTOMER_NOT_REACHABLE", today=WED, now_hour=11, state=engine.AWAIT_INFO)
    n = parse("whenever suits, after office hours", WED)
    assert engine.decide(ctx, n).unknown
    n2 = apply_label(n, {"intent": "reattempt", "day": "tomorrow", "slot": "evening", "confidence": 0.9}, WED)
    d = engine.decide(ctx, n2)
    assert d.keys == ["confirm_reattempt"] and not d.actions


async def test_fallback_through_the_service_logs_the_call(env: Env):  # noqa: F811
    env.app.state.svc.llm = classifier(openai_transport(
        '{"intent":"reattempt","day":"tomorrow","slot":"evening","confidence":0.9}'))
    awb = env.ndr()["awb"]
    conv = (await env.start(awb))["conversation_id"]
    out = await env.say(conv, "whenever suits, after office hours")
    assert "Thu, 24 Dec" in out[0] and "evening" in out[0]
    assert env.ship(awb)["status"] == "NDR"  # still waits for the customer's yes
    calls = await env.rows(db.llm_calls)
    assert len(calls) == 1 and calls[0]["ok"] and calls[0]["input_tokens"] == 400
    types = [e["type"] for e in await env.rows(db.events, awb=awb)]
    assert "LLM_FALLBACK" in types
    # rules-handled messages never reach the LLM
    await env.say(conv, "yes")
    async with env.app.state.engine.connect() as c:
        assert (await c.execute(sa.select(sa.func.count()).select_from(db.llm_calls))).scalar() == 1
    await env.app.state.svc.llm.aclose()


# --------------------------------------------------------------------------- free-tier limits

RTO = '{"i":"rto","d":null,"s":null,"c":0.95}'


def chain(handler, **kw):
    """Two models, a clock the test moves by hand, and a log of the models that were called."""
    now, called = [0.0], []

    def wrapped(request):
        model = json.loads(request.content)["model"]
        called.append(model)
        return handler(model)

    c = LLMClassifier(provider="groq", api_key="k", model=("a", "b"), clock=lambda: now[0],
                      transport=httpx.MockTransport(wrapped), **kw)
    return c, now, called


def answer(content=RTO):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}], "usage": {}})


def test_short_labels_expand_to_the_full_schema():
    assert validate(expand({"i": "reattempt", "d": "fri", "s": "morning", "c": 0.9})) == {
        "intent": "reattempt", "day": "friday", "slot": "morning", "confidence": 0.9}
    assert validate(expand({"i": "money", "d": None, "s": None, "c": 1}))["intent"] == "discount_or_refund"
    assert validate(expand({"i": ["rto"], "d": None, "s": None, "c": 1})) is None


async def test_a_repeated_phrase_costs_one_call():
    c, _, called = chain(lambda m: answer())
    first = await c.classify("Mann badal gaya")
    again = await c.classify("  mann   badal gaya. ")
    assert called == ["a"] and first.called and not again.called
    assert again.ok and again.label == first.label
    await c.classify("Mann badal gaya", confirming=True)  # a different question, so not the cached answer
    assert called == ["a", "a"]


async def test_per_minute_and_per_day_limits_spill_to_the_next_model_then_stop():
    c, now, called = chain(lambda m: answer(), rpm=2, rpd=3)
    for i in range(5):
        res = await c.classify(f"phrase {'x' * i}")
    assert called == ["a", "a", "b", "b"] and not res.called and res.label is None
    now[0] = 61
    for i in range(5, 10):
        await c.classify(f"phrase {'x' * i}")
    assert called[4:] == ["a", "b"]  # 3 a day each
    now[0] = 86400 + 62
    assert (await c.classify("next day")).model == "a"


async def test_429_moves_on_and_rests_that_model():
    c, now, called = chain(lambda m: httpx.Response(429, headers={"retry-after": "120"}) if m == "a" else answer())
    assert (await c.classify("one")).model == "b"
    await c.classify("two")
    assert called == ["a", "b", "b"]
    now[0] = 121
    await c.classify("three")
    assert called[3:] == ["a", "b"]


@pytest.mark.parametrize("text,ok", [
    ("mann badal gaya", True), ("రేపు పంపండి", True),
    ("Shastri Nagar, opposite the temple", False), ("my number is 9167021521", False), ("302 come here", False),
    ("👍👍", False), ("??", False),
])
def test_addresses_numbers_and_noise_are_never_sent(text, ok):
    assert worth_asking(text) == ok


async def test_service_gates_addresses_and_caps_calls_per_conversation(env: Env):  # noqa: F811
    seen: list = []
    env.app.state.svc.llm = classifier(openai_transport('{"i":"unknown","d":null,"s":null,"c":0.9}', seen=seen))
    conv = (await env.start(env.ndr()["awb"]))["conversation_id"]
    await env.say(conv, "Shastri Nagar opposite the temple")
    assert not seen
    for i in range(8):
        await env.say(conv, f"blah {'z' * (i + 1)}")
    assert len(seen) == 5
    await env.app.state.svc.llm.aclose()


# --------------------------------------------------------------------------- a guess never writes


@pytest.mark.parametrize("label", [
    {"intent": "yes", "day": None, "slot": None, "confidence": 1.0},
    {"intent": "reattempt", "day": None, "slot": None, "confidence": 1.0},
    {"intent": "yes", "day": "tomorrow", "slot": "evening", "confidence": 1.0},
])
async def test_the_llm_cannot_confirm_a_booking(label):
    ctx = Ctx(reason="CUSTOMER_NOT_REACHABLE", today=WED, now_hour=11, state=engine.AWAIT_CONFIRM,
              draft={"reattempt": {"date": "2026-12-24", "slot": "evening"}})

    async def says_yes(text, ctx):
        return label

    out = await run_turn(ctx, None, "AWB", "NDR", "hmm whatever works", classifier=says_yes)  # no TMS: a write crashes
    assert out.keys == ["confirm_reattempt"] and not out.writes


@pytest.mark.parametrize("state", [engine.AWAIT_INFO, engine.AWAIT_CONFIRM])
@pytest.mark.parametrize("intent", INTENTS)
def test_no_label_writes_to_the_tms_or_closes_the_chat(intent, state):
    ctx = Ctx(reason="CUSTOMER_NOT_REACHABLE", today=WED, now_hour=11, state=state,
              draft={"reattempt": {"date": "2026-12-24", "slot": "evening"}} if state == engine.AWAIT_CONFIRM else None)
    for day, slot in ((None, None), ("tomorrow", "evening"), ("friday", None)):
        n = apply_label(parse("hmm", WED), {"intent": intent, "day": day, "slot": slot, "confidence": 1.0}, WED,
                        confirming=state == engine.AWAIT_CONFIRM)
        if n is not None:
            d = engine.decide(ctx, n)
            assert not d.actions and d.state not in (engine.CLOSED, engine.OPTED_OUT)


def test_settings_turn_it_on_with_just_a_groq_key(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER")
    monkeypatch.setenv("GROQ_API_KEY", "gsk")
    llm = from_settings(Settings(_env_file=None))
    assert llm.provider == "groq" and len(llm.models) == 3 and "gsk" not in repr(llm)
    monkeypatch.setenv("LLM_FALLBACK_ENABLED", "false")
    assert from_settings(Settings(_env_file=None)) is None


async def test_phrases_the_rules_miss_pass_with_recorded_labels():
    cases = load_cases("llm")
    without = summarize(await run_all(cases, [WED]))
    results = await run_all(cases, [WED], classifier=recorded_classifier())
    assert without["passed"] == 0  # every case here really needs the LLM
    assert summarize(results)["accuracy"] >= 0.9, [(r.case_id, r.failures) for r in results if not r.ok]


def test_a_label_with_a_day_is_a_delivery_request():
    n = apply_label(parse("I'll be back in town then", WED),
                    {"intent": "off_topic", "day": "friday", "slot": None, "confidence": 0.9}, WED)
    assert n.day.when == date(2026, 12, 25) and not n.offtopic
