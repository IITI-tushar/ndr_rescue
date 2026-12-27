"""The customer's side: a WhatsApp-style chat page behind an unguessable link.

    GET  /chat/{token}                 the page
    GET  /api/chat/{token}             the whole chat, polled by the page
    POST /api/chat/{token}/messages    {"text"} -> the whole chat, once the bot has acted on it
    POST /api/chat/{token}/call        {"press", "step"} -> what the caller says next (see app.services.voice)

The link is the only credential, so the answers hold nothing but the chat itself and what the order is.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from typing import Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import db
from app.agent import engine as eng
from app.api.ops import PAGE_HEADERS, WEB
from app.services.conversations import NotFound
from app.services.voice import NoCall, ringing
from app.timeutil import as_utc, iso_utc

router = APIRouter(tags=["customer chat"])
C, M = db.conversations, db.messages


class ChatGuard:
    """At most ``limit`` messages a minute per chat: each one may cost TMS calls."""

    def __init__(self, *, limit: int = 15, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window_s, self.clock = limit, window_s, clock
        self._sent: dict[str, deque[float]] = {}

    def allow(self, conv_id: str) -> bool:
        old = self.clock() - self.window_s
        for key in [k for k, sent in self._sent.items() if sent[-1] <= old]:
            del self._sent[key]
        sent = self._sent.setdefault(conv_id, deque(maxlen=self.limit))
        if len(sent) == self.limit and sent[0] > old:
            return False
        sent.append(self.clock())
        return True


class MessageBody(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class CallBody(BaseModel):
    press: Literal["answer", "decline", "1", "2", "3", "4", "8", "9"]
    step: Literal["choose", "confirm"] | None = None  # the question the key answers


async def _chat(request: Request, token: str) -> dict[str, Any]:
    async with request.app.state.engine.connect() as conn:
        row = (await conn.execute(sa.select(
            C.c.id, C.c.state, C.c.language, C.c.brand, C.c.ctx, C.c.human_takeover,
            db.ndrs.c["items"].label("goods")).join(
            db.ndrs, db.ndrs.c.id == C.c.ndr_row_id).where(C.c.chat_token == token))).mappings().first()
        if row is None:
            raise HTTPException(404, "This link does not work.", headers={"Cache-Control": "no-store"})
        messages = (await conn.execute(sa.select(M.c.id, M.c.author, M.c.text, M.c.created_at).where(
            M.c.conversation_id == row["id"]).order_by(M.c.id))).mappings().all()
    goods = [i.get("name") for i in row["goods"] or [] if isinstance(i, dict) and i.get("name")]
    return {"id": row["id"], "public": {
        "brand": row["brand"], "item": ", ".join(goods), "language": row["language"],
        "opted_out": row["state"] == eng.OPTED_OUT, "ringing": ringing(row),
        "messages": [{"id": m["id"], "from": {"customer": "me", "human": "team"}.get(m["author"], "bot"),
                      "text": m["text"], "at": iso_utc(as_utc(m["created_at"]))} for m in messages]}}


@router.get("/chat/{token}", include_in_schema=False)
async def page(token: str):
    return FileResponse(WEB / "chat.html", headers={**PAGE_HEADERS, "X-Robots-Tag": "noindex"})


@router.get("/api/chat/{token}")
async def read(token: str, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return (await _chat(request, token))["public"]


@router.post("/api/chat/{token}/messages")
async def write(token: str, body: MessageBody, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    conv_id = (await _chat(request, token))["id"]
    text = body.text.replace("\x00", "").strip()
    if not text:
        raise HTTPException(422, "empty message")
    if not request.app.state.chat_guard.allow(conv_id):
        raise HTTPException(429, "Too many messages. Wait a minute.", headers={"Retry-After": "60"})
    try:
        await request.app.state.svc.handle_message(conv_id, text)
    except NotFound as exc:  # the chat exists, but the stored TMS key cannot be read any more
        raise HTTPException(503, "Not available right now.") from exc
    return (await _chat(request, token))["public"]


@router.post("/api/chat/{token}/call")
async def call(token: str, body: CallBody, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    conv_id, voice = (await _chat(request, token))["id"], request.app.state.voice
    if not request.app.state.chat_guard.allow(conv_id):
        raise HTTPException(429, "Too many keys. Wait a minute.", headers={"Retry-After": "60"})
    try:
        if body.press == "answer":
            return await voice.answer(conv_id)
        if body.press == "decline":
            return await voice.decline(conv_id)
        return await voice.press(conv_id, body.press, body.step)
    except NoCall as exc:
        raise HTTPException(409, "There is no call.") from exc
    except NotFound as exc:
        raise HTTPException(503, "Not available right now.") from exc
