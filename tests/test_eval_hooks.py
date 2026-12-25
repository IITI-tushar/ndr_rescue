"""Eval hooks end to end: HTTP -> service -> agent -> FakeTMS, with the real DB schema (SQLite)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa

from app import db
from app.main import create_app
from app.settings import get_settings
from app.tms.fake import FakeTMSState, create_fake_tms

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # Wed 11:30 IST


@dataclass
class Env:
    http: httpx.AsyncClient
    fake: FakeTMSState
    key: str
    app: object

    def ndr(self, reason="CUSTOMER_NOT_REACHABLE", language="en", **kw) -> dict:
        return self.fake.add_ndr(self.fake.tenant_for(self.key), reason_code=reason, language=language,
                                 attempted_at=NOW, **kw)

    async def start(self, awb: str) -> dict:
        r = await self.http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": self.key})
        assert r.status_code == 200, r.text
        return r.json()

    async def say(self, conv_id: str, text: str) -> list[str]:
        r = await self.http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": text})
        assert r.status_code == 200, r.text
        return [m["text"] for m in r.json()["messages"]]

    def ship(self, awb: str) -> dict:
        return self.fake.tenant_for(self.key).shipments[awb]

    async def rows(self, table, **where):
        eng = self.app.state.engine
        async with eng.connect() as conn:
            q = sa.select(table)
            for k, v in where.items():
                q = q.where(table.c[k] == v)
            return (await conn.execute(q)).mappings().all()


@pytest.fixture
async def env(monkeypatch, tmp_path) -> AsyncIterator[Env]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/hooks.db")
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "")
    monkeypatch.setenv("TMS_BASE_URL", "http://fake-tms")
    monkeypatch.setenv("EVAL_HOOKS_ENABLED", "true")
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("TMS_CALL_DEADLINE_S", "1")
    get_settings.cache_clear()
    fake = FakeTMSState(seed_events=0, now=lambda: NOW, seed=3)
    tenant = fake.create_tenant("hooks")
    app = create_app(transport=httpx.ASGITransport(app=create_fake_tms(fake)), clock=lambda: NOW)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            yield Env(client, fake, tenant.api_key, app)
    get_settings.cache_clear()


async def test_start_returns_the_contract_shape_and_never_echoes_the_key(env: Env):
    awb = env.ndr()["awb"]
    body = await env.start(awb)
    assert set(body) == {"conversation_id", "messages"}
    assert len(body["messages"]) == 1 and set(body["messages"][0]) == {"text"}
    assert env.key not in str(body)
    # the key is stored encrypted, never in clear
    tenants = await env.rows(db.tenants)
    assert tenants and env.key not in str(tenants[0]["api_key_enc"])


async def test_reattempt_conversation_writes_once_and_records_outbox_and_timeline(env: Env):
    awb = env.ndr()["awb"]
    conv = (await env.start(awb))["conversation_id"]
    out = await env.say(conv, "Sorry I missed the call. Please come tomorrow evening.")
    assert "Thu, 24 Dec" in out[0] and "evening" in out[0]
    assert env.ship(awb)["status"] == "NDR"  # nothing written before the customer confirms
    out = await env.say(conv, "Yes, correct")
    assert env.ship(awb)["next_attempt"] == {"date": "2026-12-24", "slot": "evening"}
    assert "Thu, 24 Dec" in out[0]

    writes = await env.rows(db.tms_writes)
    assert [(w["action"], w["status"]) for w in writes] == [("reattempt", "succeeded")]
    types = [e["type"] for e in await env.rows(db.events, awb=awb)]
    for expected in ("NDR_INGESTED", "CONVERSATION_STARTED", "MSG_OUT", "MSG_IN", "PROPOSED", "CONFIRMED",
                     "TMS_WRITE_ATTEMPT", "TMS_WRITE_OK"):
        assert expected in types, types
    assert types.index("PROPOSED") < types.index("CONFIRMED") < types.index("TMS_WRITE_OK")
    conv_row = (await env.rows(db.conversations))[0]
    assert conv_row["state"] == "RESOLVED" and conv_row["outcome"] == "reattempt"


async def test_stop_confirms_once_then_stays_silent_even_for_a_new_conversation(env: Env):
    ev = env.ndr(language="ta")
    conv = (await env.start(ev["awb"]))["conversation_id"]
    out = await env.say(conv, "STOP")
    assert len(out) == 1 and any("\u0b80" <= ch <= "\u0bff" for ch in out[0])  # Tamil, not English
    assert env.ship(ev["awb"])["opted_out"] is True
    assert await env.say(conv, "hello?") == []
    assert await env.say(conv, "kal subah") == []
    # the shipment is opted out in the TMS: a second conversation starts silent
    again = await env.start(ev["awb"])
    assert again["messages"] == []
    assert len(await env.rows(db.opt_outs)) == 1


async def test_opt_out_registry_blocks_proactive_outreach_to_the_same_phone(env: Env):
    first = env.ndr()
    conv = (await env.start(first["awb"]))["conversation_id"]
    await env.say(conv, "stop bhejna band karo")
    assert len(await env.rows(db.opt_outs)) == 1
    second = env.ndr()
    second["customer"]["phone"] = first["customer"]["phone"]  # same person, new shipment
    svc = env.app.state.svc
    _, texts = await svc.start_conversation(env.key, second["awb"], source="poll", channel="chat")
    assert texts == []


async def test_eval_hooks_trust_the_tms_opt_out_not_the_phone_registry(env: Env):
    # The sandbox gives every NDR it creates the same phone: one STOP test must not silence the rest.
    first = env.ndr()
    conv = (await env.start(first["awb"]))["conversation_id"]
    await env.say(conv, "STOP")
    second = env.ndr()
    second["customer"]["phone"] = first["customer"]["phone"]
    assert len((await env.start(second["awb"]))["messages"]) == 1


async def test_lost_write_response_is_retried_with_the_same_key_and_books_once(env: Env):
    awb = env.ndr()["awb"]
    conv = (await env.start(awb))["conversation_id"]
    await env.say(conv, "kal subah please")
    env.fake.lose_next_writes = 1  # the write lands, the response is lost
    out = await env.say(conv, "yes")
    ship = env.ship(awb)
    assert ship["next_attempt"] == {"date": "2026-12-24", "slot": "morning"}
    assert [e["event"] for e in ship["timeline"]].count("REATTEMPT_SCHEDULED") == 1
    assert "Thu, 24 Dec" in out[0]
    writes = await env.rows(db.tms_writes)
    assert len(writes) == 1 and writes[0]["status"] == "succeeded"


async def test_unknown_write_is_flagged_and_the_sweeper_finishes_it_with_the_same_key(env: Env):
    awb = env.ndr()["awb"]
    conv = (await env.start(awb))["conversation_id"]
    await env.say(conv, "kal subah please")
    env.fake.fail_next = [500] * 40  # the write and its verification read both fail
    out = await env.say(conv, "yes")
    assert env.ship(awb)["status"] == "NDR"
    assert "confirm" in out[0].lower()  # "being confirmed with the courier"
    [row] = await env.rows(db.tms_writes)
    assert row["status"] == "unknown"
    state = await env.app.state.svc.transcript(conv)
    assert state["needs_attention"] and state["attention_reason"] == "write_unknown"

    env.fake.fail_next = []
    svc = env.app.state.svc
    assert await svc.sweep_outbox(older_than_s=-1) == 1
    assert env.ship(awb)["next_attempt"] == {"date": "2026-12-24", "slot": "morning"}
    [row] = await env.rows(db.tms_writes)
    assert row["status"] == "succeeded"
    assert [e["event"] for e in env.ship(awb)["timeline"]].count("REATTEMPT_SCHEDULED") == 1


async def test_same_intent_twice_is_one_write(env: Env):
    awb = env.ndr()["awb"]
    a = (await env.start(awb))["conversation_id"]
    b = (await env.start(awb))["conversation_id"]  # a second conversation for the same AWB
    for conv in (a, b):
        await env.say(conv, "kal subah please")
        await env.say(conv, "yes")
    assert [e["event"] for e in env.ship(awb)["timeline"]].count("REATTEMPT_SCHEDULED") == 1
    assert len(await env.rows(db.tms_writes)) == 1


async def test_tick_sends_one_reminder_then_hands_off(env: Env):
    awb = env.ndr()["awb"]
    conv = (await env.start(awb))["conversation_id"]
    r1 = await env.http.post(f"/api/eval/conversations/{conv}/tick")
    assert len(r1.json()["messages"]) == 1
    r2 = await env.http.post(f"/api/eval/conversations/{conv}/tick")
    assert r2.json()["messages"] == []
    state = (await env.http.get(f"/api/eval/conversations/{conv}")).json()
    assert state["state"] == "HANDOFF" and state["needs_attention"]
    assert state["messages"][0]["from"] == "bot"


async def test_unknown_awb_is_404_and_bad_body_is_422(env: Env):
    r = await env.http.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": env.key})
    assert r.status_code == 404
    assert (await env.http.post("/api/eval/conversations", json={"awb": "x"})).status_code == 422
    assert (await env.http.post("/api/eval/conversations/zzz/messages", json={"text": "hi"})).status_code == 404


async def test_hooks_are_404_when_the_flag_is_off(env: Env, monkeypatch):
    env.app.state.settings.eval_hooks_enabled = False
    r = await env.http.post("/api/eval/conversations", json={"awb": "x", "tms_api_key": env.key})
    assert r.status_code == 404


async def test_concurrent_messages_to_one_conversation_are_serialised(env: Env):
    import asyncio

    awb = env.ndr()["awb"]
    conv = (await env.start(awb))["conversation_id"]
    await env.say(conv, "kal subah please")
    results = await asyncio.gather(*(env.say(conv, "yes") for _ in range(5)))
    assert [e["event"] for e in env.ship(awb)["timeline"]].count("REATTEMPT_SCHEDULED") == 1
    assert sum(1 for r in results if r and "Thu, 24 Dec" in r[0]) >= 1


async def test_phone_is_encrypted_and_masked_at_rest(env: Env):
    ev = env.ndr()
    await env.start(ev["awb"])
    [row] = await env.rows(db.ndrs)
    assert ev["customer"]["phone"] not in str(row["phone_enc"])
    assert row["phone_masked"].startswith(ev["customer"]["phone"][:2]) and "•" in row["phone_masked"]
