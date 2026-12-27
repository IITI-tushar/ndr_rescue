"""Ops console: login, the pages, and the JSON they poll.

    GET  /console, /console/metrics, /demo   the pages (they redirect to the login page without a session)
    GET  /console/login, POST the same  {"password"} -> session cookie
    POST /console/logout
    GET  /api/ops/filters               what the filter boxes offer
    GET  /api/ops/conversations         one page of the list
    GET  /api/ops/conversations/{id}    one shipment: card, messages, merged timeline
    GET  /api/ops/slots                 what can be booked now
    POST /api/ops/conversations/{id}/case      {"do": "take_over" | "release" | "close"}
    POST /api/ops/conversations/{id}/messages  {"text"}: write to the customer
    POST /api/ops/conversations/{id}/actions   {"action", ...}: reschedule, fix the address, ...
    GET  /api/ops/metrics               the numbers, with the list's filters and a period
    GET  /api/ops/brands                brands with rules of their own (app/brands.yaml)
    GET  /api/ops/demo                  how far the simulated customers are
    POST /api/ops/demo/chats            {"reason", "language"}: a fresh sandbox NDR and its chat
    POST /api/ops/demo/chats/{id}/silence    the customer does not answer: reminder, call, handoff
    POST /api/ops/demo/simulation       {"customers"}

One shared password (``OPS_PASSWORD``; the console is off without it) and a signed, expiring cookie. Every
``/api/ops`` route gets the session check from its router, so a new route cannot forget it. Every change is a POST
with a JSON body: with the SameSite=Lax cookie, another site cannot send one.
"""

from __future__ import annotations

import datetime as dt
import hmac
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.brands import configured
from app.crypto import session_token, session_valid
from app.services.console import STATES
from app.services.conversations import NotFound, UpstreamUnavailable
from app.services.demo import CUSTOMERS
from app.services.desk import Refused, bookable

WEB = Path(__file__).resolve().parent.parent / "web"
COOKIE = "ops_session"
SESSION_S = 12 * 3600

PAGE_HEADERS = {
    "Cache-Control": "no-store",
    # Second line of defence for customer text: no inline script or outside resource can run or load.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


DEMO_HEADERS = {**PAGE_HEADERS, "Content-Security-Policy": f"{PAGE_HEADERS['Content-Security-Policy']}; frame-src 'self'"}


class LoginGuard:
    """Counts wrong passwords, per address and overall.

    The address comes from X-Forwarded-For, which a client can fake, so the overall limit is what stops a
    guessing script. When it trips nobody can log in for a few minutes; open sessions keep working.
    """

    def __init__(self, *, per_address: int = 5, overall: int = 30, window_s: float = 300.0,
                 clock: Callable[[], float] = time.monotonic):
        self.per_address, self.overall, self.window_s, self.clock = per_address, overall, window_s, clock
        self._failures: deque[tuple[float, str]] = deque()  # never longer than ``overall``

    def wait_s(self, address: str) -> int:
        """Seconds until this address may try again. 0: go ahead."""
        now = self.clock()
        while self._failures and self._failures[0][0] <= now - self.window_s:
            self._failures.popleft()
        mine = [t for t, a in self._failures if a == address]
        waits = [0.0]
        if len(mine) >= self.per_address:
            waits.append(mine[-self.per_address] + self.window_s - now)
        if len(self._failures) >= self.overall:
            waits.append(self._failures[0][0] + self.window_s - now)
        return int(-(-max(waits) // 1))

    def failed(self, address: str) -> None:
        self._failures.append((self.clock(), address))


def _logged_in(request: Request) -> bool:
    password = request.app.state.settings.ops_password
    return bool(password) and session_valid(request.cookies.get(COOKIE), password,
                                            request.app.state.svc.clock().timestamp())


def require_session(request: Request, response: Response) -> None:
    if not _logged_in(request):
        raise HTTPException(401, "log in first", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"


# --------------------------------------------------------------------------- pages and login

pages = APIRouter(prefix="/console", include_in_schema=False)
demo_pages = APIRouter(include_in_schema=False)


def _page(request: Request, name: str, headers: dict[str, str] = PAGE_HEADERS):
    if _logged_in(request):
        return FileResponse(WEB / name, headers=headers)
    path = request.url.path  # one of our own routes, so it is safe to send the browser back there
    return RedirectResponse("/console/login" + (f"?next={path}" if path != "/console" else ""), 303,
                            headers={"Cache-Control": "no-store"})


class LoginBody(BaseModel):
    password: str = Field(max_length=256, repr=False)


@pages.get("")
async def console_page(request: Request):
    return _page(request, "console.html")


@pages.get("/metrics")
async def metrics_page(request: Request):
    return _page(request, "metrics.html")


@demo_pages.get("/demo")
async def demo_page(request: Request):
    return _page(request, "demo.html", DEMO_HEADERS)


@pages.get("/login")
async def login_page(request: Request):
    if _logged_in(request):
        return RedirectResponse("/console", 303, headers={"Cache-Control": "no-store"})
    return FileResponse(WEB / "login.html", headers=PAGE_HEADERS)


@pages.post("/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, bool]:
    settings, guard = request.app.state.settings, request.app.state.login_guard
    if not settings.ops_password:
        raise HTTPException(503, "The console is off: OPS_PASSWORD is not set on the server.")
    address = request.client.host if request.client else "?"
    if wait := guard.wait_s(address):
        raise HTTPException(429, f"Too many wrong passwords. Try again in {-(-wait // 60)} min.",
                            headers={"Retry-After": str(wait)})
    if not hmac.compare_digest(body.password.encode(), settings.ops_password.encode()):
        guard.failed(address)
        raise HTTPException(401, "Wrong password.")
    expires = int(request.app.state.svc.clock().timestamp()) + SESSION_S
    response.set_cookie(COOKIE, session_token(expires, settings.ops_password), max_age=SESSION_S, path="/",
                        httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return {"ok": True}


@pages.post("/logout")
async def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


# --------------------------------------------------------------------------- data

api = APIRouter(prefix="/api/ops", dependencies=[Depends(require_session)], tags=["ops console"])
Text = Annotated[str | None, Query(max_length=64)]


@api.get("/filters")
async def filters(request: Request, tenant: Text = None):
    return await request.app.state.console.filters(tenant)


@api.get("/conversations")
async def conversations(
    request: Request, tenant: Text = None, state: Literal[STATES] | None = None, reason: Text = None,
    brand: Annotated[str | None, Query(max_length=100)] = None, language: Text = None, outcome: Text = None,
    q: Text = None, page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 50,
):
    return await request.app.state.console.list_rows(
        tenant_id=tenant, state=state, reason=reason, brand=brand, language=language, outcome=outcome, q=q,
        page=page, per_page=per_page)


@api.get("/conversations/{row_id}")
async def conversation(row_id: str, request: Request):
    try:
        return await request.app.state.console.detail(row_id)
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc


# --------------------------------------------------------------------------- what the desk can do


class CaseBody(BaseModel):
    do: Literal["take_over", "release", "close"]


class DeskMessage(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class ActionBody(BaseModel):
    action: Literal["reattempt", "address_update", "prepaid", "rto"]
    day: dt.date | None = None
    slot: Literal["morning", "afternoon", "evening"] | None = None
    line1: str = Field("", max_length=200)
    landmark: str = Field("", max_length=120)
    pincode: str = Field("", pattern=r"^([1-9][0-9]{5})?$")
    reason: str = Field("", max_length=300)  # why, when the one-write rule is overridden


def _refusal(exc: NotFound | Refused) -> HTTPException:
    if isinstance(exc, NotFound):
        return HTTPException(404, str(exc))
    return HTTPException(exc.status, {"message": exc.message, "needs_reason": exc.needs_reason})


@api.get("/slots")
async def slots(request: Request):
    return bookable(request.app.state.svc)


@api.post("/conversations/{row_id}/case")
async def case(row_id: str, body: CaseBody, request: Request) -> dict[str, str]:
    """Answers with the chat's id: taking over an NDR that nobody has messaged creates the chat."""
    desk = request.app.state.desk
    try:
        if body.do == "take_over":
            return {"id": await desk.take_over(row_id)}
        await (desk.release(row_id) if body.do == "release" else desk.close(row_id))
        return {"id": row_id}
    except (NotFound, Refused) as exc:
        raise _refusal(exc) from exc


@api.post("/conversations/{row_id}/messages")
async def send(row_id: str, body: DeskMessage, request: Request) -> dict[str, bool]:
    try:
        await request.app.state.desk.send(row_id, body.text)
    except (NotFound, Refused) as exc:
        raise _refusal(exc) from exc
    return {"ok": True}


@api.post("/conversations/{row_id}/actions")
async def act(row_id: str, body: ActionBody, request: Request) -> dict[str, str]:
    try:
        return {"result": await request.app.state.desk.act(
            row_id, body.action, day=body.day, slot=body.slot, line1=body.line1, landmark=body.landmark,
            pincode=body.pincode, reason=body.reason)}
    except (NotFound, Refused) as exc:
        raise _refusal(exc) from exc


# --------------------------------------------------------------------------- metrics


@api.get("/metrics")
async def metrics(
    request: Request, tenant: Text = None, reason: Text = None,
    brand: Annotated[str | None, Query(max_length=100)] = None, language: Text = None,
    since: dt.date | None = None, until: dt.date | None = None,
):
    return await request.app.state.metrics.read(tenant_id=tenant, since=since, until=until, reason=reason, brand=brand,
                                                language=language)


# --------------------------------------------------------------------------- demo


class DemoChat(BaseModel):
    reason: Literal["CUSTOMER_NOT_REACHABLE", "ADDRESS_ISSUE", "COD_NOT_READY", "CUSTOMER_REFUSED",
                    "FUTURE_DELIVERY_REQUESTED"]
    language: Literal[tuple(CUSTOMERS)]
    brand: Literal[tuple(configured())] | None = None  # None: as the sandbox sends it


class Simulation(BaseModel):
    customers: int = Field(20, ge=1, le=50)


@api.get("/brands")
async def brands() -> dict[str, str]:
    """The brands with rules of their own, and what those are."""
    return {name: rules.describe() for name, rules in configured().items()}


@api.get("/demo")
async def demo_status(request: Request):
    return request.app.state.demo.simulation


@api.post("/demo/chats")
async def demo_chat(body: DemoChat, request: Request) -> dict[str, str]:
    try:
        return await request.app.state.demo.start(body.reason, body.language, body.brand)
    except (NotFound, UpstreamUnavailable) as exc:
        raise HTTPException(502, {"message": "The TMS sandbox is not answering. Try again in a minute."}) from exc


@api.post("/demo/chats/{row_id}/silence")
async def demo_silence(row_id: str, request: Request) -> dict[str, str]:
    try:
        return {"result": await request.app.state.demo.skip_wait(row_id)}
    except NotFound as exc:
        raise _refusal(exc) from exc


@api.post("/demo/simulation")
async def simulate(body: Simulation, request: Request):
    demo = request.app.state.demo
    if not demo.simulate(body.customers):
        raise HTTPException(409, {"message": "Simulated customers are still running."})
    return demo.simulation
