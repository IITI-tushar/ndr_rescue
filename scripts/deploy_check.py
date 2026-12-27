"""Checks a deployed app from the outside, against the real TMS sandbox. One to two minutes, up to five after the first start.

    .venv/bin/python -m scripts.deploy_check https://your-app.onrender.com

Needs OPS_PASSWORD and TMS_API_KEY in the environment or in .env, the same ones as on the server. It leaves two demo
chats in the account "Demo chats" and one new NDR on the live key.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

import httpx

from app.settings import get_settings
from app.tms import RateLimiter, TMSClient


async def main(url: str, wait_s: float) -> int:
    s, failed = get_settings(), 0

    def report(ok: bool | None, what: str) -> None:
        nonlocal failed
        failed += ok is False
        print({True: "ok    ", False: "FAILED", None: "skip  "}[ok], what)

    async with httpx.AsyncClient(base_url=url.rstrip("/"), timeout=90) as http:
        t0 = time.monotonic()
        up = (await http.get("/livez")).status_code == 200
        report(up, f"the app answers ({time.monotonic() - t0:.1f} s)")
        report((await http.get("/healthz")).status_code == 200, "the database answers")
        report((await http.get("/api/ops/metrics")).status_code == 401, "the data needs a login")
        login = await http.post("/console/login", json={"password": s.ops_password or ""})
        report(login.status_code == 200, "login with OPS_PASSWORD")
        if login.status_code != 200:
            return failed

        r = await http.post("/api/ops/demo/chats", json={"reason": "CUSTOMER_NOT_REACHABLE", "language": "hinglish"})
        report(r.status_code == 200, "a demo chat starts")
        if r.status_code == 200:
            chat = r.json()
            for text in ("parso shaam ko bhej do", "haan"):
                r = await http.post(f"/api{chat['chat_url']}/messages", json={"text": text})
            row = (await http.get(f"/api/ops/conversations/{chat['id']}")).json()
            report(row["outcome"] == "reattempt", "the customer books a slot, and the TMS confirms it")
            r = await http.post("/api/ops/demo/chats", json={"reason": "CUSTOMER_NOT_REACHABLE", "language": "en"})
            report(r.status_code == 200, "a second demo chat starts")
        if r.status_code == 200:
            second = r.json()
            for _ in ("reminder", "call"):
                r = await http.post(f"/api/ops/demo/chats/{second['id']}/silence", json={})
            for press, step in (("answer", None), ("2", "choose"), ("1", "confirm")):
                r = await http.post(f"/api{second['chat_url']}/call", json={"press": press, "step": step})
            row = (await http.get(f"/api/ops/conversations/{second['id']}")).json()
            report(row["outcome"] == "reattempt", "a silent customer gets a call and books by key")
            m = (await http.get("/api/ops/metrics", params={"tenant": chat["tenant"]})).json()
            report(m["rescued"] >= 1, f"the metrics count it ({m['rescued']} of {m['contacted']} demo chats rescued)")

        if not s.demo_tms_api_key:
            report(None, "live intake: no TMS_API_KEY here")
            return failed
        async with TMSClient(s.demo_tms_api_key, base_url=s.tms_base_url, limiter=RateLimiter()) as tms:
            awb = (await tms.create_sandbox_ndr(reason_code="CUSTOMER_NOT_REACHABLE", language="en"))["awb"]
        source, t0 = None, time.monotonic()
        while source is None and time.monotonic() - t0 < wait_s:
            await asyncio.sleep(2)
            rows = (await http.get("/api/ops/conversations", params={"q": awb})).json()["rows"]
            if rows:
                detail = (await http.get(f"/api/ops/conversations/{rows[0]['id']}")).json()
                source = next((e["detail"].get("source") for e in detail["timeline"] if e["type"] == "NDR_INGESTED"), "?")
        report(source is not None, f"live intake finds a new NDR ({time.monotonic() - t0:.0f} s, via {source})" + (
            "" if source else ". After the first start the app imports 2,000 old ones (about 3 minutes), and new ones wait "
                              "for that. Run this again in a few minutes"))
        report(source == "webhook" or None, "the TMS webhook reaches the app" + (
            "" if source == "webhook" else ": not seen. The TMS drops some, so try again before you worry"))
    return failed


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("url")
    p.add_argument("--wait", type=float, default=240.0, help="seconds to wait for the live intake")
    args = p.parse_args()
    sys.exit(1 if asyncio.run(main(args.url, args.wait)) else 0)
