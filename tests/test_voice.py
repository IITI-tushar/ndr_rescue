"""The one call after an unanswered reminder."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from conftest import Desk

from app.services.scheduler import run_due_timers


class Call:
    """A demo chat whose phone rings."""

    def __init__(self, desk: Desk, chat: dict):
        self.desk, self.chat = desk, chat

    async def press(self, key: str, step: str | None = None) -> dict:
        r = await self.desk.http.post(f"/api{self.chat['chat_url']}/call", json={"press": key, "step": step})
        assert r.status_code == 200, r.text
        return r.json()

    async def code(self, key: str, step: str | None = None) -> int:
        return (await self.desk.http.post(f"/api{self.chat['chat_url']}/call", json={"press": key, "step": step})).status_code

    async def page(self) -> dict:
        return (await self.desk.http.get(f"/api{self.chat['chat_url']}")).json()

    async def seen(self) -> dict:
        return (await self.desk.http.get(f"/api/ops/conversations/{self.chat['id']}")).json()

    async def bookings(self) -> list:
        account = next(t for t in self.desk.fake.tenants.values() if t is not self.desk.tenant)
        awb = (await self.seen())["shipment"]["awb"]
        return self.desk.fake.timeline_events(account.api_key, awb, "REATTEMPT_SCHEDULED")


async def ring(desk: Desk, language: str = "en", reason: str = "CUSTOMER_NOT_REACHABLE", *, first: tuple = (), **kw) -> Call:
    r = await desk.http.post("/api/ops/demo/chats", json={"reason": reason, "language": language, **kw})
    call = Call(desk, r.json())
    for text in first:
        await desk.http.post(f"/api{call.chat['chat_url']}/messages", json={"text": text})
    assert not (await call.page())["ringing"]
    for expected in ("reminder", "call"):
        r = await desk.http.post(f"/api/ops/demo/chats/{call.chat['id']}/silence", json={})
        assert r.json()["result"] == expected
    assert (await call.page())["ringing"]
    return call


@pytest.mark.parametrize("language, voice, booked", [("en", "en-IN", "booked"), ("hinglish", "hi-IN", "book ho gayi"),
                                                     ("hi", "hi-IN", "बुक हो गई"), ("ta", "ta-IN", "பதிவு செய்யப்பட்டது")])
async def test_a_slot_is_booked_by_keys_after_it_was_read_out(desk: Desk, language: str, voice: str, booked: str):
    call = await ring(desk, language)
    menu = await call.press("answer")
    assert menu["voice"] == voice and menu["step"] == "choose" and menu["keys"] == ["1", "2", "3", "4", "8", "9"]
    assert len(menu["say"]) == 7 and "–" not in " ".join(menu["say"])
    assert not (await call.page())["ringing"]
    question = await call.press("2", "choose")
    assert question["step"] == "confirm" and question["keys"] == ["1", "2"] and "24" in question["say"][0]
    assert await call.bookings() == []
    done = await call.press("1", "confirm")
    assert done["step"] == "over" and done["keys"] == [] and booked in done["say"][0]
    assert len(await call.bookings()) == 1
    body = await call.seen()
    assert body["outcome"] == "reattempt" and body["language"] == language
    events = [e["type"] for e in body["timeline"]]
    assert [events.count(t) for t in ("CALL_RINGING", "CALL_ANSWERED", "CALL_MISSED")] == [1, 1, 0]
    assert any(m["text"].startswith("☎ 2") for m in body["messages"])


async def test_a_double_click_never_confirms_what_was_not_read_out(desk: Desk):
    call = await ring(desk)
    await call.press("answer")
    again = [await call.press("1", "choose") for _ in range(3)] + list(
        await asyncio.gather(*(call.press("1", "choose") for _ in range(3))))
    assert {a["step"] for a in again} == {"confirm"} and await call.bookings() == []
    done = await asyncio.gather(*(call.press("1", "confirm") for _ in range(3)))
    assert {a["step"] for a in done} == {"over"} and len(await call.bookings()) == 1


async def test_no_goes_back_to_the_menu_and_a_return_is_confirmed_too(desk: Desk):
    call = await ring(desk)
    await call.press("answer")
    await call.press("1", "choose")
    back = await call.press("2", "confirm")
    assert back["step"] == "choose" and "nothing has been changed" in back["say"][0]
    assert (await call.press("8", "choose"))["step"] == "confirm"
    await call.press("1", "confirm")
    assert (await call.seen())["outcome"] == "rto"


async def test_a_question_left_open_in_the_chat_is_asked_again_on_the_call(desk: Desk):
    call = await ring(desk, first=("tomorrow evening",))
    said = await call.press("answer")
    assert said["step"] == "confirm" and "24 Dec" in " ".join(said["say"]) and "Reply Yes" not in " ".join(said["say"])
    await call.press("1", "confirm")
    assert len(await call.bookings()) == 1


async def test_nine_and_decline_and_silence_go_to_the_desk(desk: Desk):
    call = await ring(desk)
    await call.press("answer")
    assert (await call.press("9", "choose"))["step"] == "over"
    assert (await call.seen())["attention_reason"] == "customer_asked_human"

    call = await ring(desk)
    assert (await call.press("decline"))["step"] == "over"
    assert (await call.seen())["state"] == "HANDOFF" and await call.code("answer") == 409

    call = await ring(desk)
    assert await run_due_timers(desk.svc) == desk.now + timedelta(seconds=60)
    desk.now += timedelta(seconds=60)
    await run_due_timers(desk.svc)
    body = await call.seen()
    assert body["state"] == "HANDOFF" and "CALL_MISSED" in [e["type"] for e in body["timeline"]]
    assert not (await call.page())["ringing"]

    call = await ring(desk)  # picks up, then hangs up without choosing
    await call.press("answer")
    desk.now += timedelta(minutes=30)
    await run_due_timers(desk.svc)
    assert (await call.seen())["state"] == "HANDOFF"


async def test_writing_or_a_takeover_stops_the_ringing(desk: Desk):
    call = await ring(desk)
    await desk.http.post(f"/api{call.chat['chat_url']}/messages", json={"text": "tomorrow"})
    assert not (await call.page())["ringing"] and await call.code("answer") == 409
    call = await ring(desk)
    await desk.http.post(f"/api/ops/conversations/{call.chat['id']}/case", json={"do": "take_over"})
    assert not (await call.page())["ringing"] and await call.code("answer") == 409


async def test_a_takeover_during_the_call_ends_it(desk: Desk):
    call = await ring(desk)
    await call.press("answer")
    await desk.http.post(f"/api/ops/conversations/{call.chat['id']}/case", json={"do": "take_over"})
    said = await call.press("1", "choose")
    assert said["step"] == "over" and await call.bookings() == []


async def test_a_missing_address_is_asked_for_in_the_chat(desk: Desk):
    call = await ring(desk, reason="ADDRESS_ISSUE")
    menu = await call.press("answer")
    assert menu["keys"] == ["8", "9"] and "in this chat" in " ".join(menu["say"])
    assert (await call.press("1", "choose"))["step"] == "choose"  # not on offer
    call = await ring(desk, reason="CUSTOMER_REFUSED", brand="Strict Demo Brand")
    assert "8" not in (await call.press("answer"))["keys"]


async def test_keys_need_a_call(desk: Desk):
    r = await desk.http.post("/api/ops/demo/chats", json={"reason": "COD_NOT_READY", "language": "en"})
    call = Call(desk, r.json())
    assert [await call.code(k) for k in ("answer", "1", "decline")] == [409, 409, 409]
    assert await call.code("7") == 422
    assert (await desk.http.post("/api/chat/nope/call", json={"press": "answer"})).status_code == 404


async def quiet(desk: Desk, **delta) -> dict:
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    for minutes in (15, 30):
        desk.now += timedelta(minutes=minutes)
        await run_due_timers(desk.svc)
    return await desk.detail(awb, tms=False)


async def test_no_call_at_night_or_when_it_is_switched_off(desk: Desk):
    desk.svc.settings = desk.svc.settings.model_copy(update={"voice_call_enabled": False})
    assert (await quiet(desk))["state"] == "HANDOFF"
    desk.svc.settings = desk.svc.settings.model_copy(update={"voice_call_enabled": True})
    assert (await quiet(desk))["state"] == "AWAIT_INFO"  # ringing
    desk.now += timedelta(hours=10)  # after 9 pm IST
    await desk.login()  # the session has run out
    body = await quiet(desk)
    assert body["state"] == "HANDOFF" and "CALL_RINGING" not in [e["type"] for e in body["timeline"]]
