from datetime import timedelta

import pytest

from app.tms import TMSClientError, TMSUnavailable, TMSWriteUnknown, idempotency_key


def _tomorrow(env) -> str:
    d = env.state.ist_today() + timedelta(days=1)
    if d.weekday() == 6:
        d += timedelta(days=1)
    return d.isoformat()


# ---------------------------------------------------------------- reads


async def test_reads_ndr_and_shipment(env):
    first = env.state.tenant_for(env.api_key).events[0]
    async with env.client() as c:
        ndr = await c.get_ndr(first["awb"])
        ship = await c.get_shipment(first["awb"])
        missing = await c.get_ndr(first["awb"][:-1] + "X")
    assert ndr["ndr_id"] == first["ndr_id"]
    assert ship["status"] == "NDR" and ship["timeline"][0]["event"] == "DELIVERY_FAILED"
    assert missing is None


async def test_pagination_reads_every_event_once_without_tripping_rate_limit(make_env):
    env = make_env(seed_events=2000)  # 40 pages of 50, more than one minute of budget
    async with env.client() as c:
        awbs = [e["awb"] async for e in c.iter_ndrs(status="open", per_page=50)]
    assert len(awbs) == 2000 and len(set(awbs)) == 2000
    assert 429 not in env.statuses()  # our limiter kept us under the TMS limit
    assert sum(env.clock.sleeps) >= 60  # ...by actually waiting for the next window


async def test_retries_5xx_with_backoff_then_succeeds(env):
    env.state.fail_next = [500, 500, 503]
    awb = env.state.tenant_for(env.api_key).events[0]["awb"]
    async with env.client() as c:
        ship = await c.get_shipment(awb)
    assert ship["awb"] == awb
    assert env.statuses()[:4] == [500, 500, 503, 200]
    backoffs = env.clock.sleeps
    assert len(backoffs) == 3 and backoffs[0] < backoffs[1] < backoffs[2]


async def test_honours_retry_after_on_429(env):
    env.state.fail_next = [429]
    awb = env.state.tenant_for(env.api_key).events[0]["awb"]
    async with env.client() as c:
        await c.get_shipment(awb)
    assert env.clock.sleeps[0] == 3  # the fake sends Retry-After: 3


async def test_gives_up_on_reads_after_max_attempts(env):
    env.state.fail_next = [500] * 10
    async with env.client() as c:
        with pytest.raises(TMSUnavailable):
            await c.get_shipment(env.state.tenant_for(env.api_key).events[0]["awb"])
    assert env.statuses().count(500) == 6


async def test_4xx_is_not_retried(env):
    awb = env.state.tenant_for(env.api_key).events[0]["awb"]
    async with env.client() as c:
        with pytest.raises(TMSClientError) as exc:
            await c.schedule_reattempt(awb, date="2030-01-01", slot="evening")
    assert exc.value.code == "BAD_DATE" and exc.value.status == 422
    assert len(env.state.request_log) == 1


async def test_rejects_unsafe_awb_and_bad_pincode_locally(env):
    async with env.client() as c:
        with pytest.raises(TMSClientError):
            await c.get_shipment("../sandbox/tenants")
        assert (await c.check_pincode("40002"))["valid"] is False
        assert (await c.check_pincode("4000ab"))["valid"] is False
    assert env.state.request_log == []


async def test_pincode_serviceability(env):
    async with env.client() as c:
        assert (await c.check_pincode("400021"))["serviceable"] is True
        bad = await c.check_pincode("999999")
    assert bad["valid"] is True and bad["serviceable"] is False


# ---------------------------------------------------------------- idempotent writes


def test_idempotency_key_is_deterministic_and_intent_scoped():
    base = idempotency_key("t1", "AWB1", "reattempt", {"date": "2026-12-24", "slot": "evening"}, "NDR1")
    assert base == idempotency_key("t1", "AWB1", "reattempt", {"slot": "evening", "date": "2026-12-24"}, "NDR1")
    others = [
        idempotency_key("t2", "AWB1", "reattempt", {"date": "2026-12-24", "slot": "evening"}, "NDR1"),
        idempotency_key("t1", "AWB2", "reattempt", {"date": "2026-12-24", "slot": "evening"}, "NDR1"),
        idempotency_key("t1", "AWB1", "reattempt", {"date": "2026-12-24", "slot": "morning"}, "NDR1"),
        idempotency_key("t1", "AWB1", "reattempt", {"date": "2026-12-24", "slot": "evening"}, "NDR2"),
    ]
    assert base not in others and len(set(others)) == 4
    assert len(base) <= 64


async def test_lost_write_response_is_retried_with_same_key_and_books_once(env):
    awb = env.state.tenant_for(env.api_key).events[0]["awb"]
    env.state.lose_next_writes = 1  # TMS applies the write, the response never arrives
    async with env.client() as c:
        result = await c.schedule_reattempt(awb, date=_tomorrow(env), slot="evening", note="conv 1")
    assert result.replayed is True and result.attempts == 2
    assert result.response["status"] == "REATTEMPT_SCHEDULED"
    assert len(env.writes(awb, "REATTEMPT_SCHEDULED")) == 1


async def test_duplicate_submit_books_once(env):
    awb = env.state.tenant_for(env.api_key).events[1]["awb"]
    async with env.client() as c:
        first = await c.schedule_reattempt(awb, date=_tomorrow(env), slot="morning", note="a")
        # Same intent from another code path (different note) dedupes on the TMS side.
        second = await c.schedule_reattempt(awb, date=_tomorrow(env), slot="morning", note="b")
    assert first.idem_key == second.idem_key and second.replayed
    assert len(env.writes(awb, "REATTEMPT_SCHEDULED")) == 1


async def test_all_responses_lost_but_effect_verified_by_read(env):
    awb = env.state.tenant_for(env.api_key).events[2]["awb"]
    env.state.lose_write_rate = 1.0  # every write response (incl. replays) is lost
    async with env.client() as c:
        result = await c.update_address(
            awb, line1="Flat 302, Shanti Apartments, Sector 21", landmark="SBI ATM", city="Pune",
            pincode="411021",
        )
    assert result.verified is True
    assert result.response["address"]["pincode"] == "411021"
    assert len(env.writes(awb, "ADDRESS_UPDATED")) == 1


async def test_write_that_never_landed_raises_unknown_with_key(env):
    awb = env.state.tenant_for(env.api_key).events[3]["awb"]
    env.state.fail_next = [500] * 6  # every POST fails before processing; the verify read succeeds
    async with env.client() as c:
        with pytest.raises(TMSWriteUnknown) as exc:
            await c.confirm_rto(awb, reason="customer_cancelled")
        # The caller (outbox sweeper) retries later with the same intent -> same key -> books once.
        again = await c.confirm_rto(awb, reason="customer_cancelled")
    assert again.idem_key == exc.value.idem_key
    assert len(env.writes(awb, "RTO_CONFIRMED")) == 1


async def test_prepaid_and_opt_out(env):
    awb = env.state.tenant_for(env.api_key).events[4]["awb"]
    async with env.client() as c:
        prepaid = await c.switch_to_prepaid(awb)
        opted = await c.opt_out(awb)
    assert prepaid.response["payment_mode"] == "PREPAID_PENDING" and prepaid.response["payment_link"]
    assert opted.response["opted_out"] is True


async def test_api_key_never_in_repr(env):
    c = env.client()
    assert env.api_key not in repr(c)
    await c.aclose()
