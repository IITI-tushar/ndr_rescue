"""Eval hooks: the contract the graders (and our own eval harness) drive conversations through.

    POST /api/eval/conversations                {"awb", "tms_api_key"}  -> {"conversation_id", "messages":[{"text"}]}
    POST /api/eval/conversations/{id}/messages  {"text"}                -> {"messages":[{"text"}]}

Extras that do not change those two: ``GET /api/eval/conversations/{id}`` (state and transcript) and
``POST .../tick`` (first call sends the reminder, the next hands the case to ops).
When ``EVAL_HOOKS_ENABLED`` is off every route answers 404. API keys are never echoed back.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.services.conversations import NotFound, UpstreamUnavailable

router = APIRouter(prefix="/api/eval")


class StartBody(BaseModel):
    awb: str = Field(min_length=1, max_length=64)
    tms_api_key: str = Field(min_length=1, max_length=256, repr=False)


class MessageBody(BaseModel):
    text: str = Field(max_length=4000)


def _enabled(request: Request):
    if not request.app.state.settings.eval_hooks_enabled:
        raise HTTPException(404, "not found")
    return request.app.state.svc


def _msgs(texts: list[str]) -> list[dict[str, str]]:
    return [{"text": t} for t in texts]


@router.post("/conversations")
async def start(body: StartBody, request: Request):
    svc = _enabled(request)
    try:
        conv_id, texts = await svc.start_conversation(body.tms_api_key, body.awb)
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except UpstreamUnavailable as exc:
        raise HTTPException(502, "TMS unavailable, try again") from exc
    return {"conversation_id": conv_id, "messages": _msgs(texts)}


@router.post("/conversations/{conv_id}/messages")
async def message(conv_id: str, body: MessageBody, request: Request):
    svc = _enabled(request)
    try:
        texts = await svc.handle_message(conv_id, body.text)
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"messages": _msgs(texts)}


@router.get("/conversations/{conv_id}")
async def transcript(conv_id: str, request: Request):
    svc = _enabled(request)
    try:
        return await svc.transcript(conv_id)
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/conversations/{conv_id}/tick")
async def tick(conv_id: str, request: Request):
    svc = _enabled(request)
    try:
        return {"messages": _msgs(await svc.tick(conv_id))}
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
