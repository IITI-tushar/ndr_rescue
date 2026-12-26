"""The metrics against a data set small enough to count by hand."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from conftest import Desk

from app.services.metrics import ending

BOOK = ("tomorrow evening", "yes")


async def read(desk: Desk, **params) -> dict:
    r = await desk.http.get("/api/ops/metrics", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def story(desk: Desk) -> dict[str, str]:
    """Eleven failed deliveries, ten of them contacted. Everybody answers 10 minutes after the first message."""
    desk.ndr(age_min=3 * 24 * 60)  # backlog: stored, never messaged
    refused, cod = {"reason_code": "CUSTOMER_REFUSED"}, {"reason_code": "COD_NOT_READY"}
    who = {
        "booked": desk.ndr(), "paid": desk.ndr(**cod), "returned": desk.ndr(**refused), "stopped": desk.ndr(),
        "abusive": desk.ndr(), "silent": desk.ndr(language="ta"), "chatty": desk.ndr(), "booked_stopped": desk.ndr(),
        "booked_returned": desk.ndr(), "late": desk.ndr(age_min=50),
    }
    who = {name: e["awb"] for name, e in who.items()}
    while desk.ingestor._maybe_new:
        await desk.ingestor.cycle()
    desk.now += timedelta(minutes=10)
    desk.fake.lose_next_writes = 1  # the TMS books it, the answer gets lost, the retry finds it
    await desk.talk(who["booked"], *BOOK)
    await desk.talk(who["paid"], "can I pay online?", "yes")
    await desk.talk(who["returned"], "I never ordered this. Cancel it.", "yes")
    await desk.talk(who["stopped"], "STOP")
    await desk.talk(who["abusive"], "You people are useless idiots")
    await desk.talk(who["chatty"], "who won the match?")
    await desk.talk(who["booked_stopped"], *BOOK, "STOP")
    await desk.talk(who["booked_returned"], *BOOK)
    await desk.post(who["booked_returned"], "case", do="take_over")
    assert await desk.act(who["booked_returned"], "rto", reason="customer called") == "done"
    silent = (await desk.row(who["silent"]))["id"]
    assert await desk.svc.run_timer(silent, skip_wait=True) and await desk.svc.run_timer(silent, skip_wait=True)
    assert not await desk.svc.run_timer(silent, skip_wait=True)
    return who


async def test_the_numbers_match_a_hand_count(desk: Desk):
    await story(desk)
    m = await read(desk)
    assert (m["failed"], m["contacted"], m["contacted_in_time"]) == (11, 10, 9)
    assert m["replied"] == 8  # not the silent one and not the late one
    assert m["endings"] == {"rescued": 3, "returned": 2, "opted_out": 1, "closed": 1, "with_desk": 1, "open": 2}
    assert (m["resolved"], m["rescued"], m["opted_out"], m["handed_over"], m["reminded"]) == (7, 3, 2, 1, 1)
    assert m["fixes"] == {"reattempt": 2, "address": 0, "prepaid": 1}
    assert m["minutes_to_resolve"] == {"count": 7, "median": 15.0, "p90": 15.0}
    # three bookings, a payment link, two returns, two opt-outs
    assert m["writes"] == {"total": 8, "confirmed": 8, "retries": 1, "verified": 0, "unconfirmed": 0, "rejected": 0}
    assert m["llm"]["calls"] == 0 and m["llm"]["customer_messages"] == 14
    # 10 first messages, 14 answers, 1 reminder, and the desk's confirmation of the return
    assert m["cost"]["messages"] == 26 and m["cost"]["per_rescue"] == round(26 * m["cost"]["inr_per_message"] / 3, 2)


async def test_filters_and_breakdowns_add_up(desk: Desk):
    await story(desk)
    everything = await read(desk)
    for name in ("reason", "language", "brand"):
        parts = everything["by"][name]
        for key in ("contacted", "replied", "resolved", "rescued"):
            assert sum(p[key] for p in parts) == everything[key]
        for part in parts:
            alone = await read(desk, **{name: part["key"]})
            assert {k: alone[k] for k in ("contacted", "rescued")} == {k: part[k] for k in ("contacted", "rescued")}
    assert (await read(desk, reason="CUSTOMER_REFUSED"))["endings"]["returned"] == 1
    assert (await read(desk, language="ta"))["endings"]["with_desk"] == 1
    nobody = await read(desk, brand="No such brand")
    assert nobody["failed"] == 0 and nobody["minutes_to_resolve"]["median"] is None and nobody["cost"]["per_rescue"] is None


async def test_the_period_is_counted_in_indian_days(desk: Desk):
    # START is 23 Dec, 11:30 IST. One delivery failed at 00:10 IST (still the 22nd in UTC), one 20 minutes earlier.
    desk.ndr(age_min=11 * 60 + 20)
    desk.ndr(age_min=11 * 60 + 40)
    await desk.ingestor.cycle()
    assert (await read(desk, since="2026-12-23"))["failed"] == 1
    assert (await read(desk, until="2026-12-22"))["failed"] == 1
    assert (await read(desk, since="2026-12-22", until="2026-12-23"))["failed"] == 2
    assert (await read(desk, since=str(date(2026, 12, 24))))["failed"] == 0
    assert (await desk.http.get("/api/ops/metrics", params={"since": "yesterday"})).status_code == 422


async def test_test_chats_on_the_live_key_do_not_count(desk: Desk):
    awb, other = desk.ndr()["awb"], desk.ndr()["awb"]
    await desk.svc.start_conversation(desk.tenant.api_key, awb)  # an eval run on our own key
    assert (await read(desk))["failed"] == 0
    await desk.ingestor.cycle()
    assert (await read(desk))["contacted"] == 1
    grader = desk.fake.create_tenant("grader")
    theirs = desk.ndr(tenant=grader)["awb"]
    for _ in range(2):  # the same delivery twice is still one delivery
        conv_id, _ = await desk.svc.start_conversation(grader.api_key, theirs)
        for text in BOOK:
            await desk.svc.handle_message(conv_id, text)
    accounts = (await desk.http.get("/api/ops/filters")).json()["tenants"]
    [tenant] = [t["id"] for t in accounts if t["label"].startswith("Eval key")]
    m = await read(desk, tenant=tenant)
    assert (m["contacted"], m["rescued"]) == (1, 1) and len(desk.booked(other)) == 0


async def test_an_unconfirmed_booking_is_not_a_rescue_until_it_is_confirmed(desk: Desk):
    awb = desk.ndr()["awb"]
    await desk.ingestor.cycle()
    await desk.talk(awb, "tomorrow evening")
    desk.fake.error_rate = 1.0
    await desk.talk(awb, "yes")
    m = await read(desk)
    assert (m["rescued"], m["resolved"], m["endings"]["with_desk"], m["writes"]["unconfirmed"]) == (0, 0, 1, 1)
    desk.fake.error_rate = 0.0
    desk.now += timedelta(minutes=5)
    assert await desk.svc.sweep_outbox() == 1
    m = await read(desk)
    assert (m["rescued"], m["resolved"], m["writes"]["unconfirmed"]) == (1, 1, 0)


@pytest.mark.parametrize(("states", "attention", "writes", "expected"), [
    (["RESOLVED"], False, ["rto", "reattempt"], "rescued"),  # the desk booked it after a return
    (["RESOLVED"], False, ["reattempt", "rto", "prepaid"], "returned"),
    (["HANDOFF"], True, ["reattempt"], "rescued"),  # wants another day: the first one still stands
    (["OPTED_OUT"], False, ["opt_out"], "opted_out"),
    (["CLOSED"], True, [], "closed"),
    (["RESOLVED"], True, [], "with_desk"),
    (["HUMAN"], False, [], "with_desk"),
    (["AWAIT_CONFIRM"], False, [], "open"),
])
def test_endings(states, attention, writes, expected):
    assert ending(states, attention, writes) == expected
