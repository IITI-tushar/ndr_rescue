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
from app.agent.llm import LLMClassifier, apply_label, validate
from app.agent.nlu import parse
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
    res = await c.classify("Kavya here, 9167021521, flat 302 pin 411021, come whenever", reason="X", state="AWAIT_INFO",
                           names=("Kavya Sharma",))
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
    res = await c.classify("??", reason="X", state="AWAIT_INFO")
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
    res = await c.classify("le jao isko", reason="CUSTOMER_REFUSED", state="AWAIT_INFO")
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
