"""Live smoke test of the TMS client against the real sandbox.

    python -m scripts.tms_smoke            # uses TMS_API_KEY / TMS_BASE_URL from .env

Creates one fresh sandbox NDR (so the seeded 2,000 are untouched), reads it back, checks a
pincode, books a re-attempt twice with the same intent and asserts the TMS timeline shows it once.
About 8 requests. Never prints the API key or customer PII.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import timedelta

from app.safety import configure_logging
from app.settings import get_settings
from app.timeutil import ist_today
from app.tms import RateLimiter, TMSClient


async def main() -> int:
    configure_logging("INFO")
    settings = get_settings()
    if not settings.demo_tms_api_key:
        print("TMS_API_KEY is not set", file=sys.stderr)
        return 2
    async with TMSClient(
        settings.demo_tms_api_key, base_url=settings.tms_base_url, limiter=RateLimiter()
    ) as tms:
        ndr = await tms.create_sandbox_ndr(reason_code="CUSTOMER_NOT_REACHABLE", language="hi",
                                           customer_name="Smoke Test")
        awb = ndr["awb"]
        print(f"created NDR {ndr['ndr_id']} awb={awb} reason={ndr['reason_code']}")

        again = await tms.get_ndr(awb)
        assert again and again["ndr_id"] == ndr["ndr_id"], "GET /v1/ndr?awb= did not return the NDR"
        print("get_ndr ok")

        pin = await tms.check_pincode("400021")
        print(f"pincode 400021 -> valid={pin['valid']} serviceable={pin['serviceable']}")

        day = ist_today() + timedelta(days=1)
        if day.weekday() == 6:
            day += timedelta(days=1)
        first = await tms.schedule_reattempt(awb, date=day.isoformat(), slot="evening", note="smoke",
                                             scope=ndr["ndr_id"])
        second = await tms.schedule_reattempt(awb, date=day.isoformat(), slot="evening", note="smoke 2",
                                              scope=ndr["ndr_id"])
        print(f"reattempt #1 replay={first.replayed} attempts={first.attempts}; "
              f"#2 replay={second.replayed} same_key={first.idem_key == second.idem_key}")

        ship = await tms.get_shipment(awb)
        booked = [e for e in ship["timeline"] if e["event"] == "REATTEMPT_SCHEDULED"]
        print(f"shipment status={ship['status']} next_attempt={ship['next_attempt']} "
              f"REATTEMPT_SCHEDULED entries={len(booked)}")
        assert len(booked) == 1, "double booking!"
        assert second.replayed, "second submit was not deduplicated"
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
