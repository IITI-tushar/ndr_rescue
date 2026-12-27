"""Demo chats and simulated customers, on the real TMS sandbox.

Each has a TMS account of its own, created on first use. So neither can end up in the live numbers or the live queue,
use up the live account's 30 requests a minute, or be messaged a second time by the live intake.

* **A demo chat** is one fresh sandbox NDR and its opener. A person plays the customer on the chat page.
* **The simulation** replays the pilot pack's sample customers through the same code as a real chat, one at a time.
  They never ask the language model: its free quota is for people.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from pathlib import Path
from typing import Any

import httpx
import sqlalchemy as sa

from app import db
from app.crypto import decrypt
from app.services.conversations import NotFound, Services, UpstreamUnavailable
from app.tms import TMSError
from app.tms.client import create_sandbox_tenant

log = logging.getLogger("demo")

DEMO, SIM = "demo chats", "simulated customers"  # tenants.name, also the label in the console
SAMPLES = Path(__file__).resolve().parents[2] / "evals" / "data" / "sample_conversations.jsonl"
# The TMS knows no Hinglish: a customer without a language in Delhi gets it.
CUSTOMERS = {
    "en": ("en", "Bengaluru", ("Karthik Rao", "Sneha Pillai", "Arjun Das")),
    "hinglish": (None, "Delhi", ("Rahul Sharma", "Priya Gupta", "Vikram Singh")),
    "hi": ("hi", "Lucknow", ("Anita Yadav", "Suresh Mishra", "Meena Tiwari")),
    "ta": ("ta", "Chennai", ("Kavya Iyer", "Murugan Selvam", "Lakshmi Raman")),
}
GIVE_UP_AFTER = 3  # failures in a row: the TMS is down, or the account is gone


class Demo:
    def __init__(self, svc: Services):
        self.svc = svc
        self.rng = random.Random()
        self.simulation: dict[str, Any] = {"running": False, "total": 0, "done": 0, "failed": 0}
        self._task: asyncio.Task | None = None
        self._creating = asyncio.Lock()

    # ------------------------------------------------------------------ accounts

    async def _account(self, name: str) -> str:
        """The API key of the sandbox account called ``name``. Creates the account the first time."""
        t = db.tenants
        async with self._creating:
            async with self.svc.engine.connect() as conn:
                stored = (await conn.execute(sa.select(t.c.api_key_enc).where(t.c.name == name).order_by(
                    t.c.created_at.desc()).limit(1))).scalar()
            if key := decrypt(stored):
                return key
            try:
                made = await create_sandbox_tenant(self.svc.settings.tms_base_url, f"ndr-rescue {name}",
                                                   transport=self.svc.transport)
            except httpx.HTTPError as exc:
                raise UpstreamUnavailable("the TMS did not create an account") from exc
            await self.svc.upsert_tenant(made["api_key"], name=name)
            return made["api_key"]

    async def _open(self, account: str, channel: str, reason: str, language: str, city: str | None = None,
                    brand: str | None = None) -> str:
        """A new sandbox NDR, and the bot's first message to its customer. Returns the chat's id."""
        api_key = await self._account(account)
        preferred, home, names = CUSTOMERS[language]
        tms = self.svc.tms(api_key)
        try:
            ndr = await tms.create_sandbox_ndr(reason_code=reason, language=preferred, city=city or home,
                                               customer_name=self.rng.choice(names))
        except TMSError as exc:
            raise UpstreamUnavailable(str(exc)) from exc
        finally:
            if self.svc.http is None:
                await tms.aclose()
        if brand:  # the sandbox gives every new NDR the same brand, whatever is asked for
            ndr = {**ndr, "brand": brand}
        conv_id, _ = await self.svc.start_conversation(api_key, ndr["awb"], channel=channel, source=channel, ndr=ndr)
        return conv_id

    # ------------------------------------------------------------------ one chat, played by a person

    async def start(self, reason: str, language: str, brand: str | None = None) -> dict[str, str]:
        conv_id = await self._open(DEMO, "demo", reason, language, brand=brand)
        c = db.conversations
        async with self.svc.engine.connect() as conn:
            row = (await conn.execute(sa.select(c.c.tenant_id, c.c.chat_token).where(c.c.id == conv_id))).one()
        return {"id": conv_id, "tenant": row.tenant_id, "chat_url": f"/chat/{row.chat_token}"}

    async def skip_wait(self, conv_id: str) -> str:
        """The customer stays silent: do now what the timer would do later. ``reminder``, ``call``, ``handoff`` or
        ``nothing``."""
        c = db.conversations
        async with self.svc.engine.connect() as conn:
            channel = (await conn.execute(sa.select(c.c.channel).where(c.c.id == conv_id))).scalar()
        if channel != "demo":  # nobody may hurry a real customer
            raise NotFound("no such demo chat")
        if not await self.svc.run_timer(conv_id, skip_wait=True):
            return "nothing"
        async with self.svc.engine.connect() as conn:
            row = (await conn.execute(sa.select(c.c.handoff_at, c.c.ctx).where(c.c.id == conv_id))).one()
        return "handoff" if row.handoff_at else "call" if row.ctx.get("call") == "ringing" else "reminder"

    # ------------------------------------------------------------------ simulated customers

    def simulate(self, customers: int) -> bool:
        """Starts the replay in the background. False if one is running."""
        if self.simulation["running"]:
            return False
        lines = SAMPLES.read_text(encoding="utf-8").splitlines()
        cases = [json.loads(line) for line in self.rng.sample(lines, min(customers, len(lines)))]
        self.simulation = {"running": True, "total": len(cases), "done": 0, "failed": 0}
        self._task = asyncio.create_task(self._replay(cases))
        return True

    async def _replay(self, cases: list[dict[str, Any]]) -> None:
        status, in_a_row = self.simulation, 0
        try:
            for case in cases:
                try:
                    await self._play(case)
                    status["done"] += 1
                    in_a_row = 0
                except Exception as exc:  # one failed customer must not stop the others
                    log.warning("simulated customer failed: %s", type(exc).__name__)
                    status["failed"] += 1
                    in_a_row += 1
                    if in_a_row == GIVE_UP_AFTER:
                        break
        finally:
            status["running"] = False

    async def _play(self, case: dict[str, Any]) -> None:
        conv_id = await self._open(SIM, "sim", case["reason_code"], case["language"], case.get("city"))
        for text in case["customer_turns"]:
            await self.svc.handle_message(conv_id, text)
        for _ in range(2):  # whoever left the chat open is silent now: one reminder, then the desk
            await self.svc.run_timer(conv_id, skip_wait=True)

    async def settle(self) -> None:
        """Wait for the replay (tests)."""
        if self._task:
            await asyncio.gather(self._task, return_exceptions=True)

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
        await self.settle()
