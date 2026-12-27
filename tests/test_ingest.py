"""Live intake and the no-reply timers, against FakeTMS and a real (SQLite) schema, with a clock moved by hand."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa

from app import db
from app.agent import engine
from app.crypto import webhook_token
from app.main import create_app
from app.services.conversations import AlreadyContacted
from app.services.ingest import Ingestor, awb_from_webhook
from app.services.scheduler import run_due_timers
from app.settings import get_settings
from app.tms.fake import FakeTMSState, create_fake_tms

START = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # Wed 11:30 IST


class World:
    """The app, its database, a fake TMS and a movable clock."""

    def __init__(self):
        self.now = START
        self.fake = FakeTMSState(seed_events=0, now=lambda: self.now, seed=5, rate_limit=10**6)
        self.tenant = self.fake.create_tenant("demo")

    def ndr(self, age_min: float = 5, **kw) -> dict:
        kw = {"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en", **kw}
        return self.fake.add_ndr(self.tenant, attempted_at=self.now - timedelta(minutes=age_min), **kw)

    def pages_read(self) -> int:
        n = sum(path == "/v1/ndr" for _, path, _ in self.fake.request_log)
        self.fake.request_log.clear()
        return n

    async def rows(self, table, **where):
        async with self.svc.engine.connect() as conn:
            q = sa.select(table)
            for k, v in where.items():
                q = q.where(table.c[k] == v)
            return (await conn.execute(q)).mappings().all()

    async def states(self) -> dict:
        return dict(Counter(r["contact_state"] for r in await self.rows(db.ndrs)))

    async def conv(self, awb: str):
        rows = await self.rows(db.conversations, awb=awb)
        assert len(rows) == 1, f"{len(rows)} conversations for one NDR"
        return rows[0]

    async def bot_messages(self, conv_id: str) -> list[str]:
        return [m["text"] for m in await self.rows(db.messages, conversation_id=conv_id, author="bot")]


@pytest.fixture
async def w(monkeypatch, tmp_path):
    for k, v in dict(DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/ingest.db", DATABASE_URL_UNPOOLED="",
                     TMS_BASE_URL="http://fake-tms", APP_SECRET="test-secret", TMS_CALL_DEADLINE_S="1",
                     TMS_RATE_LIMIT_PER_MIN="100000", PUBLIC_BASE_URL="https://ndr.example", OUTBOX_SWEEP_S="0",
                     EVAL_HOOKS_ENABLED="true").items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    world = World()
    app = create_app(transport=httpx.ASGITransport(app=create_fake_tms(world.fake)), clock=lambda: world.now)
    async with app.router.lifespan_context(app):
        world.app, world.svc = app, app.state.svc
        world.ingestor = app.state.ingestor = Ingestor(world.svc, world.tenant.api_key)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            world.http = client
            yield world
    get_settings.cache_clear()


# --------------------------------------------------------------------------- intake


async def test_backlog_is_stored_but_only_fresh_ndrs_are_messaged(w: World):
    for i in range(230):
        w.ndr(age_min=60 * 24 * 3 + i)
    fresh = w.ndr(age_min=5)
    await w.ingestor.cycle()
    assert await w.states() == {"backlog": 230, "started": 1}
    conv = await w.conv(fresh["awb"])
    assert conv["channel"] == "chat" and conv["state"] == engine.AWAIT_INFO
    assert len(await w.bot_messages(conv["id"])) == 1
    assert len(await w.rows(db.conversations)) == 1
    assert len(await w.rows(db.events, type="NDR_INGESTED")) == 231


async def test_an_ordinary_poll_reads_two_pages_and_skips_the_database(w: World):
    for _ in range(230):
        w.ndr(age_min=60 * 24 * 3)
    await w.ingestor.cycle()
    assert w.pages_read() == 6  # page 1 to learn the total, then pages 5..1
    real, w.svc.engine = w.svc.engine, None  # any query would now fail
    await w.ingestor.cycle()
    w.svc.engine = real
    assert w.pages_read() == 2


async def test_no_raw_phone_is_stored(w: World):
    ndr = w.ndr()
    await w.ingestor.cycle()
    phone = ndr["customer"]["phone"]
    for table in (db.ndrs, db.events, db.conversations, db.messages):
        assert phone not in str([dict(r) for r in await w.rows(table)])


async def post_webhook(w: World, body, token=None):
    token = token or webhook_token(w.ingestor.tenant_id)
    return await w.http.post(f"/api/webhooks/tms/{token}", json=body)


async def test_webhook_and_poller_together_send_one_opener(w: World):
    await w.ingestor.cycle()
    ndr = w.ndr()
    assert (await post_webhook(w, {"event": "ndr.created", "data": ndr})).status_code == 200
    await w.ingestor.cycle(poll=False)
    conv = await w.conv(ndr["awb"])
    assert (await w.rows(db.ndrs))[0]["source"] == "webhook"
    await post_webhook(w, {"event": "ndr.created", "data": ndr})  # delivered twice
    await w.ingestor.cycle()
    assert (await w.conv(ndr["awb"]))["id"] == conv["id"]
    assert len(await w.bot_messages(conv["id"])) == 1


async def test_a_dropped_webhook_is_recovered_by_the_next_poll(w: World):
    for _ in range(49):
        w.ndr(age_min=60 * 24 * 3)
    await w.ingestor.cycle()
    dropped, delivered = w.ndr(), w.ndr()  # the last on page 1, and alone on page 2
    await post_webhook(w, {"data": delivered})
    await w.ingestor.cycle(poll=False)
    assert not await w.rows(db.conversations, awb=dropped["awb"])
    await w.ingestor.cycle()
    await w.conv(dropped["awb"])
    await w.conv(delivered["awb"])


async def test_webhook_needs_the_token_and_survives_junk(w: World):
    await w.ingestor.cycle()
    assert (await post_webhook(w, {"awb": "X"}, token="guess")).status_code == 404
    url = f"/api/webhooks/tms/{webhook_token(w.ingestor.tenant_id)}"
    assert (await w.http.post(url, content=b"\xff not json")).status_code == 200
    await post_webhook(w, {"data": {"awb": "../../etc"}})
    await post_webhook(w, {"data": {"awb": "DLVNOPE1"}})
    await w.ingestor.cycle()
    assert not await w.rows(db.ndrs)
    w.app.state.ingestor = None
    assert (await w.http.post(url, json={})).status_code == 404


def test_awb_is_found_in_any_reasonable_payload():
    for body in ({"awb": "A1"}, {"data": {"awb": "A1"}}, {"event": {"type": "ndr.created", "ndr": {"awb": "A1"}}}):
        assert awb_from_webhook(body) == "A1"
    for body in (None, [], "x", {}, {"awb": 5}):
        assert awb_from_webhook(body) is None


async def test_the_webhook_is_registered_once_across_restarts(w: World):
    await w.ingestor.cycle()
    await Ingestor(w.svc, w.tenant.api_key).cycle()  # a restart
    assert w.tenant.webhooks == [f"https://ndr.example/api/webhooks/tms/{webhook_token(w.ingestor.tenant_id)}"]


async def test_first_contact_survives_a_tms_outage(w: World, monkeypatch):
    ndr = w.ndr()
    await w.ingestor.cycle(poll=False)
    await w.ingestor.store([ndr], "poll")
    monkeypatch.setattr("app.services.conversations.BACKGROUND_DEADLINE_S", 0.01)
    w.fake.fail_next = [500] * 3
    assert await w.ingestor.contact_new() == 0
    assert await w.states() == {"new": 1}
    w.fake.fail_next = []
    assert await w.ingestor.contact_new() == 1
    assert await w.states() == {"started": 1}


async def test_a_new_ndr_does_not_wait_behind_a_long_queue(w: World):
    for i in range(30):
        w.ndr(age_min=60 + i)
    await w.ingestor.cycle()
    assert await w.states() == {"started": 5, "new": 25}
    fresh = w.ndr(age_min=1)
    await post_webhook(w, {"data": fresh})
    await w.ingestor.cycle(poll=False)
    await w.conv(fresh["awb"])
    polled = w.ndr(age_min=0)  # no webhook this time: found by the poll, still ahead of the queue
    await w.ingestor.cycle()
    await w.conv(polled["awb"])
    calls = [path for _, path, _ in w.fake.request_log]
    assert sum(p.startswith("/v1/shipments/") for p in calls) == 15 and calls.count("/v1/ndr") <= 4  # one call each
    assert await w.states() == {"started": 15, "new": 17}  # one batch per cycle


async def test_the_running_loop_drains_the_queue_and_stops_with_the_app(w: World):
    for i in range(12):
        w.ndr(age_min=60 + i)
    task = asyncio.create_task(w.ingestor.run())
    async with asyncio.timeout(10):
        while await w.states() != {"started": 12}:  # noqa: ASYNC110 (polling a database, nothing to wait on)
            await asyncio.sleep(0.02)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


async def test_settled_or_opted_out_shipments_get_no_message(w: World):
    booked, stopped = w.ndr(), w.ndr()
    w.tenant.shipments[booked["awb"]]["status"] = "REATTEMPT_SCHEDULED"
    w.tenant.shipments[stopped["awb"]]["opted_out"] = True
    await w.ingestor.cycle()
    for ndr in (booked, stopped):
        conv = await w.conv(ndr["awb"])
        assert conv["state"] == engine.SUPPRESSED and not await w.bot_messages(conv["id"])


async def test_an_ndr_opened_by_the_eval_hook_is_not_messaged_again(w: World):
    ndr = w.ndr()
    await w.ingestor.cycle(poll=False)
    await w.ingestor.store([ndr], "poll")
    r = await w.http.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": w.tenant.api_key})
    assert r.status_code == 200
    with pytest.raises(AlreadyContacted):
        await w.svc.start_conversation(w.tenant.api_key, ndr["awb"], channel="chat", source="poll", first_contact=True)
    await w.ingestor.cycle()
    await w.conv(ndr["awb"])


# --------------------------------------------------------------------------- timers


async def open_chat(w: World) -> str:
    ndr = w.ndr()
    await w.ingestor.cycle()
    return (await w.conv(ndr["awb"]))["id"]


async def after(w: World, **delta) -> datetime | None:
    w.now += timedelta(**delta)
    return await run_due_timers(w.svc)


async def test_one_reminder_one_call_then_a_handoff(w: World):
    conv_id = await open_chat(w)
    assert await after(w, minutes=14) == START + timedelta(minutes=15)
    assert len(await w.bot_messages(conv_id)) == 1
    await after(w, minutes=1)
    assert len(await w.bot_messages(conv_id)) == 2
    assert await after(w, minutes=29) == START + timedelta(minutes=45)
    await after(w, minutes=1)
    assert (await w.rows(db.conversations))[0]["ctx"]["call"] == "ringing"
    assert await after(w, seconds=59) == START + timedelta(minutes=46)
    await after(w, seconds=1)
    row = (await w.rows(db.conversations))[0]
    assert row["state"] == engine.HANDOFF and row["attention_reason"] == "no_reply" and row["needs_attention"]
    assert await after(w, days=2) is None
    assert len(await w.bot_messages(conv_id)) == 2


async def test_a_reply_cancels_the_timer_and_there_is_never_a_second_reminder(w: World):
    conv_id = await open_chat(w)
    await after(w, minutes=15)
    w.now += timedelta(minutes=10)
    await w.svc.handle_message(conv_id, "tomorrow")  # the bot asks for a slot
    sent = len(await w.bot_messages(conv_id))
    await after(w, minutes=20)  # the old handoff time has passed
    assert (await w.rows(db.conversations))[0]["state"] != engine.HANDOFF
    await after(w, minutes=10)  # silent for 30 minutes since the bot's question: the call, which nobody answers
    await after(w, minutes=1)
    assert (await w.rows(db.conversations))[0]["state"] == engine.HANDOFF
    assert len(await w.bot_messages(conv_id)) == sent


async def test_a_finished_chat_and_a_takeover_have_no_timer(w: World):
    done = await open_chat(w)
    await w.svc.handle_message(done, "tomorrow evening")
    await w.svc.handle_message(done, "yes")
    taken = await open_chat(w)
    async with w.svc.engine.begin() as conn:
        await conn.execute(sa.update(db.conversations).where(db.conversations.c.id == taken).values(human_takeover=True))
    assert await after(w, hours=5) is None
    assert len(await w.bot_messages(taken)) == 1


async def test_eval_conversations_never_time_out(w: World):
    ndr = w.ndr()
    r = await w.http.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": w.tenant.api_key})
    assert await after(w, hours=5) is None
    out = await w.http.post(f"/api/eval/conversations/{r.json()['conversation_id']}/messages", json={"text": "kal shaam"})
    assert out.json()["messages"]


async def test_after_a_long_outage_a_person_takes_it_instead_of_a_late_reminder(w: World):
    conv_id = await open_chat(w)
    await after(w, days=3)
    assert (await w.rows(db.conversations))[0]["state"] == engine.HANDOFF
    assert len(await w.bot_messages(conv_id)) == 1
