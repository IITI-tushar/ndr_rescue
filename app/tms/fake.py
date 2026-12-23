"""In-memory fake of the Dellivery TMS sandbox, for tests, CI and offline development.

It mirrors the behaviour we verified against the real sandbox (endpoints, payloads, error codes,
idempotency replay semantics, closing an NDR on write) and adds chaos knobs the real sandbox only
exhibits randomly:

* ``error_rate`` / ``fail_next``: 500 before the request is processed.
* ``lose_write_rate`` / ``lose_next_writes``: the write is applied, then the response is "lost" (500).
* a 30/min per-key rate limit with Retry-After, on an injectable clock.

Run it standalone with ``uvicorn --factory app.tms.fake:factory --port 8100`` (2,000 seeded NDRs and
a fixed key ``fk_local_dev_key``) or mount it in-process via ``httpx.ASGITransport(app=create_fake_tms(state))``.
"""

from __future__ import annotations

import math
import random
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.timeutil import IST, iso_utc, utcnow

REASONS = {
    "CUSTOMER_NOT_REACHABLE": ["Phone switched off, no answer at door"],
    "ADDRESS_ISSUE": [
        "Address incomplete, house number missing",
        "Could not locate, landmark needed",
        "Pincode mismatch",
    ],
    "CUSTOMER_REFUSED": ["Refused at door", "Customer says not ordered"],
    "FUTURE_DELIVERY_REQUESTED": ["Customer asked to come later"],
    "COD_NOT_READY": ["Customer did not have cash"],
}
BRANDS = ["Wakefit", "Plum", "boAt", "Sugar Cosmetics", "Mamaearth", "Bewakoof", "Lenskart Lite",
          "Bombay Shaving Co", "Snitch", "The Souled Store"]
CITIES = {"Mumbai": "400", "Delhi": "110", "Pune": "411", "Bengaluru": "560", "Chennai": "600",
          "Hyderabad": "500", "Lucknow": "226", "Patna": "800", "Coimbatore": "641", "Jaipur": "302"}
FIRST = ["Kavya", "Sneha", "Karthik", "Rahul", "Priya", "Arjun", "Meena", "Vikram", "Anita", "Suresh"]
LAST = ["Sharma", "Yadav", "Pillai", "Gupta", "Iyer", "Singh", "Reddy", "Khan", "Das", "Nair"]
ITEMS = ["Kurta", "Trimmer", "Face wash", "Earbuds", "Pillow", "T-shirt", "Sunglasses", "Lipstick"]
SLOTS = {"morning", "afternoon", "evening"}


def _err(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


@dataclass
class Tenant:
    tenant_id: str
    api_key: str
    prefix: str
    events: list[dict[str, Any]] = field(default_factory=list)
    event_status: dict[str, str] = field(default_factory=dict)  # ndr_id -> open|closed
    shipments: dict[str, dict[str, Any]] = field(default_factory=dict)
    idem: dict[str, tuple[int, dict[str, Any]]] = field(default_factory=dict)
    webhooks: list[str] = field(default_factory=list)
    hits: deque[float] = field(default_factory=deque)
    seq: int = 0


@dataclass
class FakeTMSState:
    seed_events: int = 120
    rate_limit: int = 30
    window_s: float = 60.0
    error_rate: float = 0.0
    lose_write_rate: float = 0.0
    seed: int = 7
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = utcnow
    unserviceable_prefixes: tuple[str, ...] = ("9",)
    fail_next: list[int] = field(default_factory=list)  # statuses to return before processing
    lose_next_writes: int = 0
    tenants: dict[str, Tenant] = field(default_factory=dict)  # api_key -> tenant
    request_log: list[tuple[str, str, int]] = field(default_factory=list)  # (method, path, status)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)

    # ------------------------------------------------------------------ seeding

    def create_tenant(self, name: str = "test", api_key: str | None = None) -> Tenant:
        prefix = secrets.token_hex(2).upper()
        tenant = Tenant(tenant_id=f"t{prefix.lower()}", api_key=api_key or f"fk_{secrets.token_hex(16)}",
                        prefix=prefix)
        self.tenants[tenant.api_key] = tenant
        for _ in range(self.seed_events):
            self.add_ndr(tenant)
        return tenant

    def add_ndr(
        self,
        tenant: Tenant,
        *,
        reason_code: str | None = None,
        language: str | None = "unset",
        customer_name: str | None = None,
        city: str | None = None,
        pincode: str | None = None,
        attempted_at: datetime | None = None,
    ) -> dict[str, Any]:
        rng = self.rng
        n = tenant.seq
        tenant.seq += 1
        reason = reason_code or rng.choice(list(REASONS))
        city = city or rng.choice(list(CITIES))
        lang = rng.choice(["hi", "en", "ta", None]) if language == "unset" else language
        attempted = attempted_at or (self.now() - timedelta(minutes=rng.randint(5, 600)))
        awb = f"DLV{tenant.prefix}{100000 + n}"
        event = {
            "ndr_id": f"NDR{tenant.prefix}{n + 1:05d}",
            "awb": awb,
            "brand": rng.choice(BRANDS),
            "reason_code": reason,
            "courier_remark": rng.choice(REASONS.get(reason, ["Delivery failed"])),
            "attempt_no": rng.choice([1, 2]),
            "attempted_at": iso_utc(attempted),
            "payment_mode": "COD",
            "cod_amount": rng.choice([299, 399, 499, 649, 749, 999, 1299]),
            "customer": {
                "name": customer_name or f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                "phone": f"9{rng.randint(100000000, 999999999)}",
                "preferred_language": lang,
            },
            "address": {
                "line1": f"{rng.randint(1, 400)}, {rng.choice(['Civil Lines', 'Gandhi Nagar', 'Sector 12', 'MG Road'])}",
                "city": city,
                "pincode": pincode or f"{CITIES.get(city, '110')}{rng.randint(1, 99):03d}",
            },
            "items": [{"sku": f"SKU{rng.randint(1000, 9999)}", "name": rng.choice(ITEMS), "qty": 1}],
        }
        tenant.events.append(event)
        tenant.event_status[event["ndr_id"]] = "open"
        tenant.shipments[awb] = {
            "awb": awb,
            "brand": event["brand"],
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": event["cod_amount"],
            "address": dict(event["address"]),
            "next_attempt": None,
            "opted_out": False,
            "timeline": [{"at": event["attempted_at"], "event": "DELIVERY_FAILED", "detail": reason}],
        }
        return event

    # ------------------------------------------------------------------ helpers for assertions

    def tenant_for(self, api_key: str) -> Tenant:
        return self.tenants[api_key]

    def timeline_events(self, api_key: str, awb: str, event: str) -> list[dict[str, Any]]:
        return [e for e in self.tenants[api_key].shipments[awb]["timeline"] if e["event"] == event]

    def ist_today(self) -> date:
        return self.now().astimezone(IST).date()


def _write_response(ship: dict[str, Any]) -> dict[str, Any]:
    return {
        "awb": ship["awb"],
        "status": ship["status"],
        "next_attempt": ship["next_attempt"],
        "address": ship["address"],
        "payment_mode": ship["payment_mode"],
        "payment_link": ship.get("payment_link"),
        "opted_out": ship["opted_out"],
    }


def create_fake_tms(state: FakeTMSState | None = None) -> FastAPI:
    state = state or FakeTMSState()
    app = FastAPI(title="Fake Dellivery TMS")
    app.state.fake = state

    @app.middleware("http")
    async def gatekeeper(request: Request, call_next):
        path = request.url.path
        if path in ("/", "/v1/sandbox/tenants"):
            return await call_next(request)
        auth = request.headers.get("authorization", "")
        tenant = state.tenants.get(auth.removeprefix("Bearer ").strip()) if auth.startswith("Bearer ") else None
        if tenant is None:
            return _err(401, "UNAUTHORIZED", "missing or invalid API key")
        request.state.tenant = tenant

        now = state.clock()
        while tenant.hits and tenant.hits[0] <= now - state.window_s:
            tenant.hits.popleft()
        if len(tenant.hits) >= state.rate_limit:
            retry = max(1, math.ceil(tenant.hits[0] + state.window_s - now))
            state.request_log.append((request.method, path, 429))
            return _err(429, "RATE_LIMITED", "30 requests per minute", {"Retry-After": str(retry)})
        tenant.hits.append(now)

        if state.fail_next:
            status = state.fail_next.pop(0)
            state.request_log.append((request.method, path, status))
            headers = {"Retry-After": "3"} if status == 429 else None
            return _err(status, "INTERNAL" if status >= 500 else "RATE_LIMITED", "Upstream timeout", headers)
        if state.error_rate and state.rng.random() < state.error_rate:
            state.request_log.append((request.method, path, 500))
            return _err(500, "INTERNAL", "Upstream timeout")

        response = await call_next(request)
        is_write = request.method == "POST" and path.startswith("/v1/shipments/")
        if is_write and response.status_code < 400:
            lose = state.lose_next_writes > 0 or (
                state.lose_write_rate and state.rng.random() < state.lose_write_rate
            )
            if lose:
                state.lose_next_writes = max(0, state.lose_next_writes - 1)
                state.request_log.append((request.method, path, 500))
                return _err(500, "INTERNAL", "Upstream timeout")  # write applied, response lost
        state.request_log.append((request.method, path, response.status_code))
        return response

    # ------------------------------------------------------------------ routes

    @app.get("/")
    async def docs() -> dict[str, str]:
        return {"name": "Fake Dellivery TMS", "docs": "mirrors the sandbox at /v1/*"}

    @app.post("/v1/sandbox/tenants", status_code=201)
    async def create_tenant(body: dict[str, Any]) -> dict[str, Any]:
        tenant = state.create_tenant(str(body.get("name") or "tenant"))
        return {"tenant_id": tenant.tenant_id, "api_key": tenant.api_key, "ndr_events": len(tenant.events)}

    @app.get("/v1/ndr")
    async def list_ndr(request: Request, status: str = "open", page: int = 1, per_page: int = 50,
                       awb: str | None = None) -> Any:
        tenant: Tenant = request.state.tenant
        if awb:
            data = [e for e in tenant.events if e["awb"] == awb]
            return {"data": data, "page": 1, "per_page": per_page, "total": len(data), "next_page": None}
        if page < 1 or not 1 <= per_page <= 100:
            return _err(400, "BAD_REQUEST", "page >= 1 and 1 <= per_page <= 100")
        rows = [e for e in tenant.events if tenant.event_status[e["ndr_id"]] == status]
        start = (page - 1) * per_page
        chunk = rows[start:start + per_page]
        next_page = page + 1 if start + per_page < len(rows) else None
        return {"data": chunk, "page": page, "per_page": per_page, "total": len(rows), "next_page": next_page}

    @app.get("/v1/shipments/{awb}")
    async def get_shipment(request: Request, awb: str) -> Any:
        ship = request.state.tenant.shipments.get(awb)
        if ship is None:
            return _err(404, "NOT_FOUND", f"shipment {awb} not found")
        return ship

    def _pincode_status(pin: str) -> dict[str, Any]:
        valid = len(pin) == 6 and pin.isdigit() and pin[0] != "0"
        serviceable = valid and not pin.startswith(state.unserviceable_prefixes)
        return {"pincode": pin, "valid": valid, "serviceable": serviceable}

    @app.get("/v1/pincodes/{pin}")
    async def pincode(pin: str) -> dict[str, Any]:
        return _pincode_status(pin)

    async def _idempotent(request: Request, awb: str, apply: Callable[[Tenant, dict[str, Any], dict[str, Any]], Any]) -> Any:
        tenant: Tenant = request.state.tenant
        key = request.headers.get("idempotency-key")
        if key and key in tenant.idem:
            status, body = tenant.idem[key]
            return JSONResponse(body, status_code=status, headers={"idempotent-replay": "true"})
        ship = tenant.shipments.get(awb)
        if ship is None:
            return _err(404, "NOT_FOUND", f"shipment {awb} not found")
        try:
            body = await request.json()
        except ValueError:
            body = {}
        result = apply(tenant, ship, body or {})
        if isinstance(result, JSONResponse):
            return result
        if result.pop("_close", True):  # a successful write closes the shipment's open NDRs
            for event in tenant.events:
                if event["awb"] == awb:
                    tenant.event_status[event["ndr_id"]] = "closed"
        response = _write_response(ship)
        if key:
            tenant.idem[key] = (200, response)
        return JSONResponse(response)

    def _timeline(ship: dict[str, Any], event: str, detail: str) -> None:
        ship["timeline"].append({"at": iso_utc(state.now()), "event": event, "detail": detail})

    @app.post("/v1/shipments/{awb}/reattempt")
    async def reattempt(request: Request, awb: str) -> Any:
        def apply(tenant: Tenant, ship: dict[str, Any], body: dict[str, Any]) -> Any:
            today = state.ist_today()
            last = today + timedelta(days=3)
            try:
                when = date.fromisoformat(str(body.get("date")))
            except ValueError:
                return _err(422, "BAD_DATE", "date must be YYYY-MM-DD")
            if not today <= when <= last:
                return _err(422, "BAD_DATE", f"date must be between {today} and {last}")
            if when.weekday() == 6:
                return _err(422, "BAD_DATE", "no deliveries on Sunday")
            if body.get("slot") not in SLOTS:
                return _err(422, "BAD_SLOT", "slot must be morning, afternoon or evening")
            ship["status"] = "REATTEMPT_SCHEDULED"
            ship["next_attempt"] = {"date": when.isoformat(), "slot": body["slot"]}
            _timeline(ship, "REATTEMPT_SCHEDULED", f"{when} {body['slot']}: {body.get('note') or ''}".rstrip(": "))
            return {}

        return await _idempotent(request, awb, apply)

    @app.post("/v1/shipments/{awb}/address")
    async def address(request: Request, awb: str) -> Any:
        def apply(tenant: Tenant, ship: dict[str, Any], body: dict[str, Any]) -> Any:
            pin = str(body.get("pincode") or "")
            if len(pin) != 6 or not pin.isdigit():
                return _err(422, "BAD_PINCODE", "pincode must be 6 digits")
            if not _pincode_status(pin)["serviceable"]:
                return _err(422, "NOT_SERVICEABLE", f"pincode {pin} is not serviceable")
            if not body.get("line1"):
                return _err(422, "BAD_ADDRESS", "line1 is required")
            ship["address"] = {"line1": body["line1"], "landmark": body.get("landmark") or "",
                               "city": body.get("city") or ship["address"]["city"], "pincode": pin}
            _timeline(ship, "ADDRESS_UPDATED", f"{body['line1']}, {pin}")
            return {}

        return await _idempotent(request, awb, apply)

    @app.post("/v1/shipments/{awb}/payment-mode")
    async def payment_mode(request: Request, awb: str) -> Any:
        def apply(tenant: Tenant, ship: dict[str, Any], body: dict[str, Any]) -> Any:
            if body.get("mode") != "prepaid":
                return _err(422, "BAD_MODE", "mode must be prepaid")
            ship["payment_mode"] = "PREPAID_PENDING"
            ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
            _timeline(ship, "PAYMENT_LINK_SENT", ship["payment_link"])
            return {}

        return await _idempotent(request, awb, apply)

    @app.post("/v1/shipments/{awb}/rto")
    async def rto(request: Request, awb: str) -> Any:
        def apply(tenant: Tenant, ship: dict[str, Any], body: dict[str, Any]) -> Any:
            ship["status"] = "RTO_CONFIRMED"
            ship["next_attempt"] = None
            _timeline(ship, "RTO_CONFIRMED", str(body.get("reason") or ""))
            return {}

        return await _idempotent(request, awb, apply)

    @app.post("/v1/shipments/{awb}/opt-out")
    async def opt_out(request: Request, awb: str) -> Any:
        def apply(tenant: Tenant, ship: dict[str, Any], body: dict[str, Any]) -> Any:
            ship["opted_out"] = True
            _timeline(ship, "CUSTOMER_OPTED_OUT", "")
            return {"_close": False}

        return await _idempotent(request, awb, apply)

    @app.post("/v1/webhooks")
    async def webhooks(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        url = str(body.get("url") or "")
        request.state.tenant.webhooks.append(url)
        return {"url": url, "events": ["ndr.created"]}

    @app.post("/v1/sandbox/ndr", status_code=201)
    async def sandbox_ndr(request: Request, body: dict[str, Any]) -> Any:
        reason = body.get("reason_code")
        if reason not in REASONS:
            return _err(422, "BAD_REASON", f"reason_code must be one of {sorted(REASONS)}")
        return state.add_ndr(
            request.state.tenant,
            reason_code=reason,
            language=body.get("language"),
            customer_name=body.get("customer_name"),
            city=body.get("city"),
            pincode=body.get("pincode"),
            attempted_at=state.now(),
        )

    return app


def _standalone() -> FastAPI:
    state = FakeTMSState(seed_events=2000, error_rate=0.05, lose_write_rate=0.05)
    tenant = state.create_tenant("local", api_key="fk_local_dev_key")
    print(f"Fake TMS ready. API key: {tenant.api_key} (AWB prefix DLV{tenant.prefix})")
    return create_fake_tms(state)


def factory() -> FastAPI:
    """``uvicorn --factory app.tms.fake:factory --port 8100``"""
    return _standalone()
