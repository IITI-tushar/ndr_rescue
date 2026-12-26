"""TMS webhook receiver. ``POST /api/webhooks/tms/{token}``, registered at startup by the intake task.

The TMS does not sign its calls, so the URL carries an unguessable token, and the body is only used as
a hint: the NDR itself is read back from the TMS (see ``app.services.ingest``).
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, HTTPException, Request

from app.crypto import webhook_token
from app.services.ingest import awb_from_webhook

router = APIRouter(prefix="/api/webhooks")


@router.post("/tms/{token}")
async def tms_event(token: str, request: Request) -> dict[str, bool]:
    ingestor = request.app.state.ingestor
    if ingestor is None or ingestor.tenant_id is None or not hmac.compare_digest(
            token.encode(), webhook_token(ingestor.tenant_id).encode()):
        raise HTTPException(404, "not found")
    try:
        payload = await request.json()
    except ValueError:
        payload = None  # still worth a look at the TMS
    ingestor.hint(awb_from_webhook(payload))
    return {"ok": True}
