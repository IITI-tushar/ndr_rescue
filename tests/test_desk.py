"""Human takeover, manual actions and the customer's chat page, over HTTP, against a FakeTMS."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
import sqlalchemy as sa
from conftest import Desk

from app import db
from app.agent.templates import T
from app.api.chat import ChatGuard
from app.services.scheduler import run_due_timers

THU_EVENING = {"day": "2026-12-24", "slot": "evening"}
FRI_MORNING = {"day": "2026-12-25", "slot": "morning"}


async def texts(desk: Desk, awb: str, who: str | None = None) -> list[str]:
    return [m["text"] for m in (await desk.detail(awb, tms=False))["messages"] if who in (None, m["from"])]


async def types(desk: Desk, awb: str) -> list[str]:
    return [e["type"] for e in (await desk.detail(awb, tms=False))["timeline"]]


# --------------------------------------------------------------------------- the story


async def test_customer_writes_desk_takes_over_and_reschedules_customer_sees_it(desk: Desk):
    awb = desk.ndr(language="hi")["awb"]
    await desk.ingestor.cycle()
    link = (await desk.detail(awb))["chat_url"]
    assert (await desk.http.get(link)).status_code == 200
    desk.http.cookies.clear()  # the customer has no session
    chat = (await desk.http.post(f"/api{link}/messages", json={"text": "मुझे किसी इंसान से बात करनी है"})).json()
    assert [m["from"] for m in chat["messages"]] == ["bot", "me", "bot"]

    await desk.login()
    assert (await desk.row(awb))["state"] == "HANDOFF"
    assert (await desk.post(awb, "case", do="take_over")).json()["id"] == (await desk.row(awb))["id"]
    assert (await desk.post(awb, "messages", text="नमस्ते, मैं Asha बोल रही हूँ।")).status_code == 200
    assert await desk.act(awb, "reattempt", **THU_EVENING) == "done"
    assert desk.ship(awb)["next_attempt"] == {"date": "2026-12-24", "slot": "evening"}

    chat = (await desk.http.get(f"/api{link}")).json()
    assert [m["from"] for m in chat["messages"]][-2:] == ["team", "team"]
    assert "गुरुवार, 24 दिसंबर" in chat["messages"][-1]["text"]  # confirmed in the customer's language
    assert (await desk.post(awb, "case", do="close")).status_code == 200
    row = await desk.row(awb)
    assert (row["state"], row["outcome"], row["attention"], row["attention_reason"]) == ("RESOLVED", "reattempt", False, None)
    seen = await types(desk, awb)
    for step in ("TAKEOVER", "HUMAN_MSG", "DESK_ACTION", "TMS_WRITE_OK", "CASE_CLOSED"):
        assert step in seen


# --------------------------------------------------------------------------- takeover


async def test_the_bot_is_silent_but_the_customers_messages_keep_arriving(desk: Desk):
    awb = await desk.taken()
    assert await desk.talk(awb, "tomorrow evening", "yes") == []
    assert (await texts(desk, awb, "customer")) == ["tomorrow evening", "yes"]
    assert desk.ship(awb)["status"] == "NDR" and (await desk.row(awb))["state"] == "HUMAN"


async def test_a_takeover_during_a_bot_turn_never_produces_a_bot_reply(desk: Desk, monkeypatch):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    await desk.talk(awb, "tomorrow evening")
    writing, go_on = asyncio.Event(), asyncio.Event()
    from app.tms import TMSClient
    real = TMSClient.schedule_reattempt

    async def slow(self, *a, **kw):
        writing.set()
        await go_on.wait()
        return await real(self, *a, **kw)

    monkeypatch.setattr(TMSClient, "schedule_reattempt", slow)
    turn = asyncio.create_task(desk.talk(awb, "yes"))
    await writing.wait()
    before = len(await texts(desk, awb))
    took = await asyncio.wait_for(desk.post(awb, "case", do="take_over"), 2)  # at once, not after the TMS answers
    assert took.status_code == 200
    go_on.set()
    assert await turn == []
    after = (await desk.detail(awb, tms=False))["messages"][before:]
    assert [m["from"] for m in after] == ["customer"]
    # The booking had been confirmed by the customer, so it counts, and the desk can see it.
    row = await desk.row(awb)
    assert row["state"] == "HUMAN" and row["outcome"] == "reattempt" and len(desk.booked(awb)) == 1
    assert "BOT_REPLY_HELD" in await types(desk, awb)
    assert await desk.talk(awb, "hello?") == []


async def test_a_takeover_stops_a_timer_that_is_already_firing(desk: Desk, monkeypatch):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    conv_id = (await desk.row(awb))["id"]
    desk.now += timedelta(minutes=20)
    real = desk.svc._finish

    async def late(*a, **kw):
        await desk.post(awb, "case", do="take_over")
        return await real(*a, **kw)

    monkeypatch.setattr(desk.svc, "_finish", late)
    await desk.svc.run_timer(conv_id)
    assert len(await texts(desk, awb)) == 1  # the opener, no reminder


async def test_the_desk_must_take_over_before_it_writes_or_acts(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    assert (await desk.post(awb, "messages", text="hello")).status_code == 409
    assert (await desk.act(awb, "reattempt", **THU_EVENING)).startswith("409 Take over")
    assert (await desk.post(awb, "case", do="release")).status_code == 409
    assert (await desk.post(awb, "case", do="close")).status_code == 409
    assert desk.ship(awb)["status"] == "NDR" and len(await texts(desk, awb)) == 1
    for path in ("case", "messages", "actions"):
        body = {"do": "close", "text": "x", "action": "rto"}
        assert (await desk.http.post(f"/api/ops/conversations/nope/{path}", json=body)).status_code == 404


async def test_a_backlog_row_opens_an_empty_chat_and_the_bot_never_writes_first(desk: Desk):
    awb = desk.ndr(age_min=60 * 24 * 3)["awb"]
    await desk.ingestor.cycle()
    old_id = (await desk.row(awb))["id"]
    new_id = (await desk.post(awb, "case", do="take_over")).json()["id"]
    assert old_id.startswith("ndr-") and new_id == (await desk.row(awb))["id"]
    again = await desk.http.post(f"/api/ops/conversations/{old_id}/case", json={"do": "take_over"})
    assert again.json()["id"] == new_id
    assert await texts(desk, awb) == []
    assert (await desk.post(awb, "case", do="release")).status_code == 409  # nothing for the bot to go on
    assert (await desk.post(awb, "messages", text="Hello, shall we come tomorrow?")).status_code == 200
    assert (await desk.detail(awb))["first_contact_at"]


async def test_desk_and_intake_never_open_two_chats_for_one_ndr(desk: Desk, monkeypatch):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()  # the bot has written
    row_id = (await desk.row(awb))["id"]
    async with desk.svc.engine.connect() as conn:
        ndr_id = (await conn.execute(sa.select(db.ndrs.c.id))).scalar()
    r = await desk.http.post(f"/api/ops/conversations/ndr-{ndr_id}/case", json={"do": "take_over"})
    assert r.json()["id"] == row_id
    # and the other way round: the desk was first, on an NDR that was waiting for its opener
    waiting = desk.ndr()["awb"]
    monkeypatch.setattr(desk.ingestor, "contact_new", lambda: asyncio.sleep(0))
    await desk.ingestor.cycle()
    assert (await desk.row(waiting))["state"] == "new"
    await desk.post(waiting, "case", do="take_over")
    monkeypatch.undo()
    await desk.ingestor.contact_new()
    assert await texts(desk, waiting) == []


# --------------------------------------------------------------------------- release and close


async def test_release_wakes_the_bot_without_its_old_proposal(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    await desk.talk(awb, "tomorrow evening")  # the bot has proposed it and waits for a yes
    await desk.post(awb, "case", do="take_over")
    await desk.post(awb, "messages", text="Is anyone home on Friday?")
    assert (await desk.post(awb, "case", do="release")).status_code == 200
    row = await desk.row(awb)
    assert row["state"] == "AWAIT_INFO" and not row["attention"]
    assert "day" in (await desk.talk(awb, "yes"))[0]  # asks for the day instead of booking tomorrow
    assert desk.ship(awb)["status"] == "NDR"
    await desk.talk(awb, "friday morning", "yes")
    assert desk.ship(awb)["next_attempt"] == {"date": "2026-12-25", "slot": "morning"}


async def test_after_a_release_silence_brings_the_case_back_without_a_reminder(desk: Desk):
    awb = await desk.taken()
    desk.now += timedelta(hours=3)
    await desk.post(awb, "case", do="release")
    await run_due_timers(desk.svc)
    assert (await desk.row(awb))["state"] == "AWAIT_INFO"  # not at once, although the opener is hours old
    desk.now += timedelta(minutes=31)
    await run_due_timers(desk.svc)
    row = await desk.row(awb)
    assert row["state"] == "HANDOFF" and row["attention_reason"] == "no_reply" and len(await texts(desk, awb)) == 1


async def test_a_closed_case_leaves_the_queue_and_returns_if_the_customer_writes(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    await desk.talk(awb, "I want to talk to a human")
    assert (await desk.list(state="attention"))["total"] == 1
    assert (await desk.post(awb, "case", do="close")).status_code == 200  # no takeover needed, e.g. solved by phone
    assert (await desk.row(awb))["state"] == "CLOSED" and (await desk.list(state="attention"))["total"] == 0
    assert await desk.talk(awb, "are you there?") == []
    row = await desk.row(awb)
    assert row["attention"] and row["attention_reason"] == "wrote_after_close"


# --------------------------------------------------------------------------- opt-out and promises


async def test_an_opted_out_customer_cannot_be_messaged_by_the_desk_either(desk: Desk):
    awb = await desk.taken()
    [bye] = await desk.talk(awb, "STOP")  # the desk is writing, and STOP still works
    assert bye == T["opt_out_ok"]["en"] and desk.ship(awb)["opted_out"]
    body = await desk.detail(awb)
    assert body["state"] == "OPTED_OUT" and body["opted_out"] and not body["human"] and not body["attention"]
    n = len(body["messages"])
    assert (await desk.post(awb, "messages", text="wait!")).status_code == 409
    assert (await desk.act(awb, "reattempt", **THU_EVENING)).startswith("409 This customer opted out")
    assert (await desk.post(awb, "case", do="take_over")).status_code == 409
    assert (await desk.post(awb, "case", do="release")).status_code == 409
    assert len(await texts(desk, awb)) == n and desk.ship(awb)["status"] == "NDR"


async def test_stop_counts_for_the_phones_other_orders_and_for_opt_outs_made_in_the_tms(desk: Desk):
    first, second, backlog, elsewhere = (desk.ndr(age_min=a) for a in (5, 5, 60 * 24 * 3, 60 * 24 * 3))
    for ndr in (second, backlog):
        ndr["customer"]["phone"] = first["customer"]["phone"]
    await desk.ingestor.cycle()
    await desk.post(second["awb"], "case", do="take_over")
    await desk.talk(first["awb"], "STOP")
    assert (await desk.post(second["awb"], "messages", text="hello")).status_code == 409
    assert (await desk.post(backlog["awb"], "case", do="take_over")).status_code == 409
    desk.ship(elsewhere["awb"])["opted_out"] = True
    assert (await desk.post(elsewhere["awb"], "case", do="take_over")).status_code == 409
    assert (await desk.row(elsewhere["awb"]))["id"].startswith("ndr-")


@pytest.mark.parametrize("write_lands", [True, False])
async def test_stop_is_final_even_if_the_tms_does_not_confirm_it(desk: Desk, write_lands: bool):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    if write_lands:
        desk.fake.lose_next_writes = 50
    else:
        desk.fake.error_rate = 1.0
    assert await desk.talk(awb, "STOP") == [T["opt_out_ok"]["en"]]
    desk.fake.error_rate, desk.fake.lose_next_writes = 0.0, 0
    assert await desk.talk(awb, "hello") == []
    assert (await desk.row(awb))["state"] == "OPTED_OUT"
    async with desk.svc.engine.connect() as conn:
        assert len((await conn.execute(sa.select(db.opt_outs))).all()) == 1
    if not write_lands:
        assert (await desk.row(awb))["attention_reason"] == "write_unknown"
        assert await desk.svc.sweep_outbox(older_than_s=-1) == 1
        assert not (await desk.row(awb))["attention"]
    assert desk.ship(awb)["opted_out"]


@pytest.mark.parametrize("text", ["We will refund you tomorrow.", "Ok, 20% off for you", "आपको छूट मिलेगी"])
async def test_the_desk_cannot_promise_money_either(desk: Desk, text: str):
    awb = await desk.taken()
    r = await desk.post(awb, "messages", text=text)
    assert r.status_code == 422 and "promise" in r.json()["detail"]["message"]
    assert len(await texts(desk, awb)) == 1
    assert (await desk.post(awb, "messages", text="Sorry, we can't offer a refund.")).status_code == 200
    assert (await desk.post(awb, "messages", text=" \x00 ")).status_code == 422


# --------------------------------------------------------------------------- manual actions


async def test_double_clicking_books_and_tells_the_customer_once(desk: Desk):
    awb = await desk.taken()
    got = await asyncio.gather(*(desk.act(awb, "reattempt", **THU_EVENING) for _ in range(3)))
    assert sorted(got) == ["already", "already", "done"]
    assert len(desk.booked(awb)) == 1 and len(await texts(desk, awb, "human")) == 1


async def test_a_lost_response_still_books_once(desk: Desk):
    awb = await desk.taken()
    desk.fake.lose_next_writes = 2
    assert await desk.act(awb, "reattempt", **THU_EVENING) == "done"
    assert len(desk.booked(awb)) == 1 and len(await texts(desk, awb, "human")) == 1


async def test_a_second_booking_needs_a_reason_and_really_changes_the_tms(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    await desk.talk(awb, "tomorrow evening", "yes")
    await desk.post(awb, "case", do="take_over")
    r = await desk.post(awb, "actions", action="reattempt", **FRI_MORNING)
    assert r.status_code == 409 and r.json()["detail"]["needs_reason"]
    assert "Thu, 24 Dec" in r.json()["detail"]["message"] and len(desk.booked(awb)) == 1
    assert await desk.act(awb, "reattempt", **FRI_MORNING, reason="customer called 9876543210") == "done"
    # Back to the first slot: with the first key the TMS would replay its old answer and keep Friday.
    assert await desk.act(awb, "reattempt", **THU_EVENING, reason="called again") == "done"
    assert desk.ship(awb)["next_attempt"] == {"date": "2026-12-24", "slot": "evening"} and len(desk.booked(awb)) == 3
    logged = [e["detail"] for e in (await desk.detail(awb))["timeline"] if e["type"] == "DESK_ACTION"]
    assert [d["reason"] for d in logged] == ["customer called <phone>", "called again"]


async def test_an_unconfirmed_write_is_kept_alive_or_replaced_but_never_both(desk: Desk):
    awb = await desk.taken()
    ok = desk.fake.error_rate
    real = desk.svc.tms

    def tms_down_for_writes(*a, **kw):  # the first read works, everything after it fails
        client = real(*a, **kw)
        read = client.get_shipment

        async def get_shipment(*args, **kwargs):
            desk.fake.error_rate = 0.0 if kwargs.get("priority") is None else 1.0
            try:
                return await read(*args, **kwargs)
            finally:
                desk.fake.error_rate = 1.0

        client.get_shipment = get_shipment
        return client

    desk.svc.tms = tms_down_for_writes
    assert await desk.act(awb, "reattempt", **THU_EVENING) == "pending"
    desk.svc.tms, desk.fake.error_rate = real, ok
    assert await texts(desk, awb, "human") == [] and (await desk.row(awb))["attention_reason"] == "write_unknown"

    r = await desk.post(awb, "actions", action="reattempt", **FRI_MORNING)
    assert r.json()["detail"]["needs_reason"] and "not confirmed" in r.json()["detail"]["message"]
    assert await desk.act(awb, "reattempt", **FRI_MORNING, reason="new wish") == "done"
    assert await desk.svc.sweep_outbox(older_than_s=-1) == 0  # Thursday must not come back
    assert desk.ship(awb)["next_attempt"] == {"date": "2026-12-25", "slot": "morning"} and len(desk.booked(awb)) == 1


async def test_after_an_unconfirmed_bot_booking_a_change_goes_to_the_desk(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    await desk.talk(awb, "tomorrow evening")
    desk.fake.error_rate = 1.0
    await desk.talk(awb, "yes")
    desk.fake.error_rate = 0.0
    await desk.talk(awb, "friday morning please")
    assert (await desk.row(awb))["state"] == "HANDOFF"
    await desk.svc.sweep_outbox(older_than_s=-1)
    assert desk.booked(awb) and len(desk.booked(awb)) == 1


async def test_address_payment_link_and_return(desk: Desk):
    awb = await desk.taken(city="Pune", pincode="411001")
    new = {"line1": "12, MG Road", "landmark": "City Mall", "pincode": "411021"}
    assert await desk.act(awb, "address_update", **new) == "done"
    assert desk.ship(awb)["address"] == {**new, "city": "Pune"}
    assert await desk.act(awb, "address_update", **new) == "already"
    assert (await desk.act(awb, "address_update", **{**new, "pincode": "411001"})).startswith("409")
    assert await desk.act(awb, "prepaid") == "done"
    assert desk.ship(awb)["payment_link"] in (await texts(desk, awb, "human"))[-1]
    assert await desk.act(awb, "prepaid") == "already"
    await desk.act(awb, "reattempt", **THU_EVENING)
    assert (await desk.act(awb, "rto")).startswith("409 A new attempt is already booked")
    assert await desk.act(awb, "rto", reason="customer refused by phone") == "done"
    assert desk.ship(awb)["status"] == "RTO_CONFIRMED" and (await desk.row(awb))["outcome"] == "rto"
    assert not any("12, MG Road" in str(e["detail"]) for e in (await desk.detail(awb))["timeline"] if e["source"] == "agent")


async def test_refused_actions_change_nothing_and_say_why(desk: Desk):
    awb = await desk.taken(city="Pune", pincode="411001")
    before = dict(desk.ship(awb))
    address = {"line1": "12, MG Road", "landmark": "City Mall"}
    assert "does not deliver" in await desk.act(awb, "address_update", **address, pincode="999999")
    assert "all needed" in await desk.act(awb, "address_update", line1="12", pincode="411021")
    assert (await desk.post(awb, "actions", action="address_update", **address, pincode="4110")).status_code == 422
    assert "no longer" in await desk.act(awb, "reattempt", day="2026-12-27", slot="morning")  # a Sunday
    assert "no longer" in await desk.act(awb, "reattempt", day="2026-12-23", slot="morning")  # started at 9
    assert "Pick a day" in await desk.act(awb, "reattempt")
    desk.fake.error_rate = 1.0
    assert (await desk.act(awb, "rto")).startswith("502")
    desk.fake.error_rate = 0.0
    assert desk.ship(awb) == before and await texts(desk, awb, "human") == []
    offered = (await desk.http.get("/api/ops/slots")).json()
    assert offered[0] == {"date": "2026-12-23", "slot": "afternoon"} and len(offered) == 11
    assert await desk.act(awb, "address_update", **address, pincode="411021") == "done"  # a refusal is no first write


# --------------------------------------------------------------------------- the customer's page


async def test_the_chat_link_shows_the_chat_and_nothing_else(desk: Desk):
    ndr = desk.ndr()
    await desk.ingestor.cycle()
    await desk.talk(ndr["awb"], "you idiot")
    link = (await desk.detail(ndr["awb"]))["chat_url"]
    desk.http.cookies.clear()
    page = await desk.http.get(link)
    assert "script-src 'self'" in page.headers["content-security-policy"] and page.headers["referrer-policy"] == "no-referrer"
    r = await desk.http.get(f"/api{link}")
    assert r.headers["cache-control"] == "no-store"
    assert set(r.json()) == {"brand", "item", "language", "opted_out", "ringing", "messages"}
    for private in (ndr["awb"], ndr["customer"]["phone"], ndr["customer"]["name"], "abusive", "CLOSED"):
        assert private not in r.text
    for bad in ("nope", "x" * 300):
        assert (await desk.http.get(f"/api/chat/{bad}")).status_code == 404
        assert (await desk.http.post(f"/api/chat/{bad}/messages", json={"text": "hi"})).status_code == 404
    for text in ("", "  ", "\x00", "x" * 1001):
        assert (await desk.http.post(f"/api{link}/messages", json={"text": text})).status_code == 422


async def test_the_customer_books_by_themselves_and_can_stop(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    link = (await desk.detail(awb))["chat_url"]
    for text in ("tomorrow evening", "yes"):
        chat = (await desk.http.post(f"/api{link}/messages", json={"text": text})).json()
    assert len(desk.booked(awb)) == 1 and "Thu, 24 Dec" in chat["messages"][-1]["text"]
    chat = (await desk.http.post(f"/api{link}/messages", json={"text": "STOP"})).json()
    assert chat["opted_out"] and chat["messages"][-1]["text"] == T["opt_out_ok"]["en"]


async def test_a_flood_of_messages_is_stopped(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    link = (await desk.detail(awb))["chat_url"]
    codes = [(await desk.http.post(f"/api{link}/messages", json={"text": "hi"})).status_code for _ in range(17)]
    assert codes == [200] * 15 + [429] * 2


def test_chat_guard_counts_per_chat_and_forgets():
    now = [0.0]
    guard = ChatGuard(limit=2, window_s=60, clock=lambda: now[0])
    assert guard.allow("a") and guard.allow("a") and not guard.allow("a") and guard.allow("b")
    now[0] = 61
    assert guard.allow("a") and list(guard._sent) == ["a"]
