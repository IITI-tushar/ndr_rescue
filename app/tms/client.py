"""Client for the Dellivery TMS.

What the TMS team told us, and what probing the sandbox confirmed:

* 30 requests per minute per API key, then 429 with Retry-After.
* Random 500s ("Upstream timeout") on reads *and* writes.
* Writes accept an Idempotency-Key. Same key => the stored first response is replayed
  (header ``idempotent-replay: true``) — even if the body differs. No key => no dedupe.
* A write can succeed while its response is lost. Retrying with the *same* key is safe;
  retrying with a fresh key double-books the courier.

So this client:

1. Rate-limits itself per key (sliding window, a little under 30/min) with priorities, so
   conversation traffic is never starved by the NDR poller.
2. Retries 5xx / 429 / network errors with exponential backoff + jitter inside a deadline,
   and never retries a 4xx (the request itself is wrong).
3. Derives the Idempotency-Key deterministically from the *intent* (tenant, NDR, shipment,
   action, business fields) so every retry, restart or duplicate submit reuses it.
4. If a write's retries run out, reads the shipment to check whether the write landed
   before reporting failure (``TMSWriteUnknown``) — it never retries with a new key.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

import httpx

log = logging.getLogger("tms")

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]

_AWB_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DIGITS_RE = re.compile(r"^\d{1,10}$")

SLOTS = ("morning", "afternoon", "evening")


# --------------------------------------------------------------------------- errors


class TMSError(Exception):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


class TMSClientError(TMSError):
    """4xx: the request is wrong (BAD_DATE, NOT_SERVICEABLE, NOT_FOUND...). Retrying will not help."""


class TMSUnavailable(TMSError):
    """Retries exhausted (5xx, 429 or network) within the call deadline."""


class TMSWriteUnknown(TMSError):
    """A write's retries ran out and reading the shipment did not show its effect.

    The caller must keep the intent (and its idempotency key) and retry later with the same key.
    """

    def __init__(self, message: str, *, idem_key: str, action: str, awb: str):
        super().__init__(message)
        self.idem_key = idem_key
        self.action = action
        self.awb = awb


# --------------------------------------------------------------------------- rate limiting


class Priority(IntEnum):
    WRITE = 0  # write-backs (and their verification reads): never starved
    READ = 1  # reads on a customer's critical path
    POLL = 2  # background NDR polling: only uses spare capacity


class RateLimiter:
    """Sliding-window limiter, one window per API key, shared by every client using that key.

    ``limit`` requests per ``window_s``; READ may use ``limit - write_reserve``; POLL may use
    ``limit - poller_reserve``. A 429's Retry-After blocks the whole key via :meth:`penalize`.
    Safe without locks: asyncio is single-threaded and check-then-append has no ``await``.
    """

    def __init__(
        self,
        limit: int = 28,
        window_s: float = 60.0,
        *,
        write_reserve: int = 2,
        poller_reserve: int = 8,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ):
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self.limit = limit
        self.window_s = window_s
        self.write_reserve = min(write_reserve, limit - 1)
        self.poller_reserve = min(poller_reserve, limit - 1)
        self._clock = clock
        self._sleep = sleep
        self._windows: dict[str, deque[float]] = {}
        self._blocked_until: dict[str, float] = {}

    def _cap(self, priority: Priority) -> int:
        if priority == Priority.WRITE:
            return self.limit
        if priority == Priority.READ:
            return self.limit - self.write_reserve
        return self.limit - self.poller_reserve

    def _prune(self, key: str, now: float) -> deque[float]:
        window = self._windows.setdefault(key, deque())
        while window and window[0] <= now - self.window_s:
            window.popleft()
        return window

    def used(self, key: str) -> int:
        return len(self._prune(key, self._clock()))

    def penalize(self, key: str, retry_after_s: float) -> None:
        until = self._clock() + max(retry_after_s, 0.0)
        self._blocked_until[key] = max(self._blocked_until.get(key, 0.0), until)

    async def acquire(self, key: str, priority: Priority = Priority.READ) -> float:
        """Wait for a slot; returns the seconds spent waiting."""
        waited = 0.0
        cap = self._cap(priority)
        while True:
            now = self._clock()
            window = self._prune(key, now)
            blocked_until = self._blocked_until.get(key, 0.0)
            if now >= blocked_until and len(window) < cap:
                window.append(now)
                return waited
            wait = max(blocked_until - now, 0.0)
            if len(window) >= cap:
                # The (len - cap)th oldest request must age out before we are under the cap.
                wait = max(wait, window[len(window) - cap] + self.window_s - now)
            wait = max(wait, 0.01)
            await self._sleep(wait)
            waited += wait


# --------------------------------------------------------------------------- idempotency


def key_fingerprint(api_key: str) -> str:
    """Stable, non-reversible id for an API key (safe to log and to key limiters/tables by)."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def idempotency_key(tenant: str, awb: str, action: str, intent: dict[str, Any], scope: str = "") -> str:
    """Deterministic Idempotency-Key for one business intent.

    ``intent`` holds only the fields that define *what* is being done (date+slot, the address,...),
    not free text such as notes, so a retry from a different code path still dedupes.
    ``scope`` is the NDR id: a fresh failure on the same shipment is a new, legitimate intent.
    The TMS replays the first response for a reused key even if the body differs, so the intent
    must be in the key: otherwise a genuine change would be silently dropped.
    """
    canonical = json.dumps(intent, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    raw = "|".join([tenant, scope, awb, action, canonical])
    return "ndr-" + hashlib.sha256(raw.encode()).hexdigest()[:40]


@dataclass(frozen=True)
class WriteResult:
    action: str
    awb: str
    idem_key: str
    response: dict[str, Any]
    attempts: int
    replayed: bool = False  # the TMS answered from its idempotency store
    verified: bool = False  # responses were lost; effect confirmed by reading the shipment


@dataclass
class WriteEvent:
    """Lifecycle of one write, for the outbox: ``intent`` (before the first POST), then exactly one of
    ``succeeded`` | ``verified`` (responses lost, effect seen on the shipment) | ``unknown`` | ``rejected``."""

    stage: str
    action: str
    awb: str
    idem_key: str
    payload: dict[str, Any]
    scope: str = ""
    attempts: int = 0
    replayed: bool = False
    error: str | None = None
    response: dict[str, Any] | None = None


@dataclass
class AttemptInfo:
    method: str
    path: str
    attempt: int
    status: int | None
    error: str | None
    elapsed_ms: int
    idem_key: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- client


class TMSClient:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str,
        limiter: RateLimiter,
        http: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
        deadline_s: float = 25.0,
        max_attempts: int = 6,
        base_delay_s: float = 0.4,
        max_delay_s: float = 8.0,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
        rng: Callable[[], float] = random.random,
        observer: Callable[[AttemptInfo], None] | None = None,
        write_hook: Callable[[WriteEvent], Awaitable[None]] | None = None,
    ):
        if not api_key:
            raise ValueError("api_key is required")
        self._api_key = api_key
        self.tenant = key_fingerprint(api_key)
        self.base_url = base_url.rstrip("/")
        self.limiter = limiter
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(transport=transport, timeout=timeout_s)
        self.timeout_s = timeout_s
        self.deadline_s = deadline_s
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self._sleep = sleep
        self._clock = clock
        self._rng = rng
        self._observer = observer
        self._write_hook = write_hook

    def __repr__(self) -> str:  # never show the key
        return f"TMSClient(tenant={self.tenant}, base_url={self.base_url})"

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> TMSClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ transport core

    def _backoff(self, attempt: int) -> float:
        # "Equal jitter": half fixed, half random, so retries spread out but never hammer at ~0s.
        ceiling = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
        return ceiling / 2 + self._rng() * ceiling / 2

    @staticmethod
    def _parse_error(resp: httpx.Response) -> tuple[str | None, str]:
        try:
            err = resp.json().get("error") or {}
            return err.get("code"), err.get("message") or resp.text[:200]
        except (ValueError, AttributeError):
            return None, resp.text[:200]

    @staticmethod
    def _parse_retry_after(value: str | None) -> float:
        try:
            return min(max(float(value), 0.0), 60.0) if value else 2.0
        except ValueError:
            return 2.0

    def _notify(self, info: AttemptInfo) -> None:
        if self._observer:
            try:
                self._observer(info)
            except Exception:  # an observer bug must never break a TMS call
                log.exception("TMS attempt observer failed")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        priority: Priority,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        idem_key: str | None = None,
    ) -> tuple[httpx.Response, int]:
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}
        if idem_key:
            headers["Idempotency-Key"] = idem_key
        started = self._clock()
        attempt = 0
        while True:
            attempt += 1
            await self.limiter.acquire(self.tenant, priority)
            t0 = self._clock()
            retry_after: float | None = None
            status: int | None = None
            try:
                resp = await self._http.request(
                    method, self.base_url + path, params=params, json=body, headers=headers,
                    timeout=self.timeout_s,
                )
            except httpx.TransportError as exc:  # timeouts, resets, DNS...
                error = type(exc).__name__
            else:
                status = resp.status_code
                if status < 400:
                    self._notify(AttemptInfo(method, path, attempt, status, None,
                                             int((self._clock() - t0) * 1000), idem_key))
                    if attempt > 1:
                        log.info("tms %s %s ok after %d attempts", method, path, attempt)
                    return resp, attempt
                code, message = self._parse_error(resp)
                error = f"{status} {code or ''}".strip()
                if status == 429:
                    retry_after = self._parse_retry_after(resp.headers.get("retry-after"))
                    self.limiter.penalize(self.tenant, retry_after)
                elif status < 500:
                    self._notify(AttemptInfo(method, path, attempt, status, error,
                                             int((self._clock() - t0) * 1000), idem_key))
                    raise TMSClientError(f"{method} {path}: {message}", status=status, code=code)
            self._notify(AttemptInfo(method, path, attempt, status, error,
                                     int((self._clock() - t0) * 1000), idem_key))

            delay = retry_after if retry_after is not None else self._backoff(attempt)
            elapsed = self._clock() - started
            if attempt >= self.max_attempts or elapsed + delay > self.deadline_s:
                log.warning("tms %s %s giving up after %d attempts (%s)", method, path, attempt, error)
                raise TMSUnavailable(
                    f"{method} {path} failed after {attempt} attempts: {error}", status=status, code=error
                )
            log.info("tms %s %s attempt %d failed (%s); retrying in %.1fs", method, path, attempt, error, delay)
            await self._sleep(delay)

    async def _get_json(self, path: str, *, priority: Priority, params: dict[str, Any] | None = None) -> Any:
        resp, _ = await self._request("GET", path, priority=priority, params=params)
        return resp.json()

    @staticmethod
    def _check_awb(awb: str) -> str:
        if not isinstance(awb, str) or not _AWB_RE.match(awb):
            raise TMSClientError(f"invalid AWB {awb!r}", code="INVALID_AWB")
        return awb

    # ------------------------------------------------------------------ reads

    async def list_ndrs(
        self, *, status: str = "open", page: int = 1, per_page: int = 50, priority: Priority = Priority.POLL
    ) -> dict[str, Any]:
        return await self._get_json(
            "/v1/ndr", priority=priority, params={"status": status, "page": page, "per_page": per_page}
        )

    async def iter_ndrs(
        self,
        *,
        status: str = "open",
        per_page: int = 50,
        priority: Priority = Priority.POLL,
        max_pages: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield every NDR event, following ``next_page`` until it is null."""
        page: int | None = 1
        pages = 0
        while page:
            body = await self.list_ndrs(status=status, page=page, per_page=per_page, priority=priority)
            for event in body.get("data") or []:
                yield event
            pages += 1
            next_page = body.get("next_page")
            if not next_page or next_page <= page or (max_pages and pages >= max_pages):
                break
            page = next_page

    async def get_ndr(self, awb: str, *, priority: Priority = Priority.READ) -> dict[str, Any] | None:
        body = await self._get_json("/v1/ndr", priority=priority, params={"awb": self._check_awb(awb)})
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, list):
            matches = [e for e in data if e.get("awb") == awb]
            return matches[-1] if matches else None
        if isinstance(data, dict):
            return data
        return None

    async def get_shipment(self, awb: str, *, priority: Priority = Priority.READ) -> dict[str, Any]:
        return await self._get_json(f"/v1/shipments/{self._check_awb(awb)}", priority=priority)

    async def check_pincode(self, pincode: str, *, priority: Priority = Priority.READ) -> dict[str, Any]:
        """``{"pincode", "valid", "serviceable"}``. Obvious garbage is rejected locally (no call)."""
        pincode = (pincode or "").strip()
        if not _DIGITS_RE.match(pincode) or len(pincode) != 6:
            return {"pincode": pincode, "valid": False, "serviceable": False, "checked_locally": True}
        return await self._get_json(f"/v1/pincodes/{pincode}", priority=priority)

    # ------------------------------------------------------------------ writes

    async def _emit(self, event: WriteEvent) -> None:
        if self._write_hook:
            try:
                await self._write_hook(event)
            except Exception:  # bookkeeping must never fail or double a customer's write
                log.exception("TMS write hook failed")

    async def _write(
        self,
        action: str,
        awb: str,
        path: str,
        payload: dict[str, Any],
        *,
        intent: dict[str, Any],
        scope: str,
        landed: Callable[[dict[str, Any]], bool],
    ) -> WriteResult:
        self._check_awb(awb)
        key = idempotency_key(self.tenant, awb, action, intent, scope)

        def ev(stage: str, **kw: Any) -> WriteEvent:
            return WriteEvent(stage, action, awb, key, intent, scope, **kw)

        await self._emit(ev("intent"))  # the outbox row exists before anything can go wrong
        try:
            resp, attempts = await self._request(
                "POST", path, priority=Priority.WRITE, body=payload, idem_key=key
            )
        except TMSClientError as exc:
            await self._emit(ev("rejected", error=exc.code or str(exc)))
            raise
        except TMSUnavailable as exc:
            # The write may have landed with every response lost. Look before reporting failure.
            try:
                shipment = await self.get_shipment(awb, priority=Priority.WRITE)
            except TMSError as read_exc:
                await self._emit(ev("unknown", error=str(exc)[:200]))
                raise TMSWriteUnknown(
                    f"{action} on {awb}: {exc}; verification read failed: {read_exc}",
                    idem_key=key, action=action, awb=awb,
                ) from exc
            if landed(shipment):
                log.warning("tms %s on %s: responses lost but effect verified on shipment", action, awb)
                await self._emit(ev("verified", attempts=self.max_attempts, response=shipment))
                return WriteResult(action, awb, key, shipment, self.max_attempts, verified=True)
            await self._emit(ev("unknown", error=str(exc)[:200]))
            raise TMSWriteUnknown(
                f"{action} on {awb}: {exc}; shipment does not show it yet",
                idem_key=key, action=action, awb=awb,
            ) from exc
        replayed = resp.headers.get("idempotent-replay", "").lower() == "true"
        log.info("tms %s on %s ok (attempts=%d, replay=%s)", action, awb, attempts, replayed)
        body = resp.json()
        await self._emit(ev("succeeded", attempts=attempts, replayed=replayed, response=body))
        return WriteResult(action, awb, key, body, attempts, replayed=replayed)

    async def schedule_reattempt(
        self, awb: str, *, date: str, slot: str, note: str = "", scope: str = ""
    ) -> WriteResult:
        if slot not in SLOTS:
            raise TMSClientError(f"slot must be one of {SLOTS}", code="BAD_SLOT")
        intent = {"date": date, "slot": slot}
        return await self._write(
            "reattempt", awb, f"/v1/shipments/{awb}/reattempt", {**intent, "note": note},
            intent=intent, scope=scope,
            landed=lambda s: s.get("status") == "REATTEMPT_SCHEDULED" and s.get("next_attempt") == intent,
        )

    async def update_address(
        self, awb: str, *, line1: str, landmark: str, city: str, pincode: str, scope: str = ""
    ) -> WriteResult:
        intent = {"line1": line1.strip(), "landmark": landmark.strip(), "city": city.strip(),
                  "pincode": pincode.strip()}

        def landed(s: dict[str, Any]) -> bool:
            addr = s.get("address") or {}
            return all(addr.get(k) == intent[k] for k in ("line1", "landmark", "pincode"))

        return await self._write(
            "address", awb, f"/v1/shipments/{awb}/address", intent, intent=intent, scope=scope, landed=landed
        )

    async def switch_to_prepaid(self, awb: str, *, scope: str = "") -> WriteResult:
        intent = {"mode": "prepaid"}
        return await self._write(
            "prepaid", awb, f"/v1/shipments/{awb}/payment-mode", intent, intent=intent, scope=scope,
            landed=lambda s: str(s.get("payment_mode", "")).startswith("PREPAID"),
        )

    async def confirm_rto(self, awb: str, *, reason: str, scope: str = "") -> WriteResult:
        # The reason is free text and not part of the intent: an RTO is an RTO.
        return await self._write(
            "rto", awb, f"/v1/shipments/{awb}/rto", {"reason": reason}, intent={}, scope=scope,
            landed=lambda s: s.get("status") == "RTO_CONFIRMED",
        )

    async def opt_out(self, awb: str, *, scope: str = "") -> WriteResult:
        return await self._write(
            "opt_out", awb, f"/v1/shipments/{awb}/opt-out", {}, intent={}, scope=scope,
            landed=lambda s: s.get("opted_out") is True,
        )

    # ------------------------------------------------------------------ sandbox / setup

    async def register_webhook(self, url: str) -> dict[str, Any]:
        resp, _ = await self._request("POST", "/v1/webhooks", priority=Priority.READ, body={"url": url})
        return resp.json()

    async def create_sandbox_ndr(
        self, *, reason_code: str, language: str | None = None, customer_name: str = "Test Customer",
        **extra: Any,
    ) -> dict[str, Any]:
        """Sandbox only: create a fresh NDR (demo and live eval). Not idempotent by design."""
        body = {"reason_code": reason_code, "language": language, "customer_name": customer_name, **extra}
        resp, _ = await self._request("POST", "/v1/sandbox/ndr", priority=Priority.READ, body=body)
        return resp.json()


async def create_sandbox_tenant(
    base_url: str, name: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """POST /v1/sandbox/tenants -> {"tenant_id", "api_key", "ndr_events"}. Retries 5xx a few times."""
    async with httpx.AsyncClient(transport=transport, timeout=15) as http:
        for attempt in range(1, 6):
            resp = await http.post(base_url.rstrip("/") + "/v1/sandbox/tenants", json={"name": name})
            if resp.status_code < 500:
                resp.raise_for_status()
                return resp.json()
            await asyncio.sleep(0.5 * attempt)
        resp.raise_for_status()
        return resp.json()
