"""Ops console, read side: login, list, filters, one shipment. Real (SQLite) schema and a FakeTMS."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa

from app import db
from app.api.ops import COOKIE, WEB, LoginGuard
from app.crypto import session_token, session_valid
from app.main import create_app
from app.safety import mask_phones, mask_text
from app.services.ingest import Ingestor
from app.settings import get_settings
from app.tms.fake import FakeTMSState, create_fake_tms

START = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # Wed 11:30 IST
PASSWORD = "desk-pässword"


class Desk:
    def __init__(self):
        self.now = START
        self.fake = FakeTMSState(seed_events=0, now=lambda: self.now, seed=5, rate_limit=10**6)
        self.tenant = self.fake.create_tenant("demo")

    def ndr(self, age_min: float = 5, tenant=None, **kw) -> dict:
        kw = {"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en", **kw}
        return self.fake.add_ndr(tenant or self.tenant, attempted_at=self.now - timedelta(minutes=age_min), **kw)

    async def login(self, password: str = PASSWORD) -> httpx.Response:
        return await self.http.post("/console/login", json={"password": password})

    async def list(self, **params) -> dict:
        r = await self.http.get("/api/ops/conversations", params=params)
        assert r.status_code == 200, r.text
        return r.json()

    async def row(self, awb: str) -> dict:
        rows = (await self.list(q=awb))["rows"]
        assert len(rows) == 1
        return rows[0]

    async def detail(self, awb: str, *, tms: bool = True) -> dict:
        path = f"/api/ops/conversations/{(await self.row(awb))['id']}"
        body = (await self.http.get(path)).json()
        if tms:  # the first look only starts the TMS read
            await self.app.state.console.shipments.settle()
            body = (await self.http.get(path)).json()
        return body

    def shipment_reads(self) -> int:
        n = sum(path.startswith("/v1/shipments/") for _, path, _ in self.fake.request_log)
        self.fake.request_log.clear()
        return n


@pytest.fixture
async def d(monkeypatch, tmp_path):
    for k, v in dict(DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path}/console.db", DATABASE_URL_UNPOOLED="",
                     TMS_BASE_URL="http://fake-tms", APP_SECRET="test-secret", TMS_CALL_DEADLINE_S="1",
                     TMS_RATE_LIMIT_PER_MIN="100000", PUBLIC_BASE_URL="", OUTBOX_SWEEP_S="0",
                     OPS_PASSWORD=PASSWORD).items():
        monkeypatch.setenv(k, v)
    desk = Desk()
    monkeypatch.setenv("TMS_API_KEY", desk.tenant.api_key)
    get_settings.cache_clear()
    app = create_app(transport=httpx.ASGITransport(app=create_fake_tms(desk.fake)), clock=lambda: desk.now)
    async with app.router.lifespan_context(app):
        desk.app, desk.svc = app, app.state.svc
        desk.ingestor = Ingestor(desk.svc, desk.tenant.api_key)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app") as client:
            desk.http = client
            yield desk
    get_settings.cache_clear()


@pytest.fixture
async def desk(d: Desk):
    assert (await d.login()).status_code == 200
    return d


# --------------------------------------------------------------------------- login


async def test_nothing_is_served_without_a_session(d: Desk):
    d.ndr()
    await d.ingestor.cycle()
    paths = [p for p in (await d.http.get("/openapi.json")).json()["paths"] if p.startswith("/api/ops")]
    assert len(paths) >= 3
    for cookie in (None, "", "junk", "9999999999.junk", "²." + "0" * 64, session_token(9999999999, "other password")):
        headers = {"cookie": f"{COOKIE}={cookie}".encode()} if cookie is not None else {}
        for path in paths:
            r = await d.http.get(path.replace("{row_id}", "ndr-1"), headers=headers)
            assert r.status_code == 401 and r.json() == {"detail": "log in first"}, (path, cookie)
        page = await d.http.get("/console", headers=headers)
        assert page.status_code == 303 and page.headers["location"] == "/console/login"


async def test_login_sets_a_guarded_cookie_and_logout_removes_it(d: Desk):
    r = await d.login()
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    page = await d.http.get("/console")
    assert page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"]
    data = await d.http.get("/api/ops/conversations")
    assert data.status_code == 200 and data.headers["cache-control"] == "no-store"
    assert (await d.http.get("/console/login")).status_code == 303
    await d.http.post("/console/logout")
    assert (await d.http.get("/api/ops/conversations")).status_code == 401


async def test_the_cookie_is_https_only_behind_https(d: Desk):
    r = await d.http.post("https://app/console/login", json={"password": PASSWORD})
    assert "secure" in r.headers["set-cookie"].lower()


async def test_a_session_expires(desk: Desk):
    desk.now += timedelta(hours=11)
    assert (await desk.http.get("/api/ops/conversations")).status_code == 200
    desk.now += timedelta(hours=2)
    assert (await desk.http.get("/api/ops/conversations")).status_code == 401


def test_a_session_cannot_be_extended_or_outlive_a_password_change():
    token = session_token(1000, "a")
    assert session_valid(token, "a", now=999) and not session_valid(token, "a", now=1000)
    assert not session_valid(token.replace("1000.", "2000."), "a", now=999)
    assert not session_valid(token, "b", now=999)


async def test_wrong_passwords_are_rate_limited(d: Desk):
    for _ in range(5):
        assert (await d.login("nope")).status_code == 401
    blocked = await d.login()  # even the right one, or the limit would tell a script when it has guessed it
    assert blocked.status_code == 429 and 0 < int(blocked.headers["retry-after"]) <= 300


def test_login_guard_limits_per_address_and_overall():
    now = [0.0]
    guard = LoginGuard(per_address=2, overall=5, window_s=100, clock=lambda: now[0])
    guard.failed("a")
    now[0] = 10
    guard.failed("a")
    assert guard.wait_s("a") == 90 and guard.wait_s("b") == 0
    for address in "bcd":  # a script that fakes a new address every time
        guard.failed(address)
    assert guard.wait_s("z") == 90
    now[0] = 101
    assert guard.wait_s("a") == 0 and guard.wait_s("z") == 0


async def test_the_console_is_off_without_a_password(d: Desk):
    d.app.state.settings = d.app.state.settings.model_copy(update={"ops_password": None})
    assert (await d.login("")).status_code == 503
    forged = {"cookie": f"{COOKIE}={session_token(9999999999, '')}"}
    assert (await d.http.get("/api/ops/conversations", headers=forged)).status_code == 401


# --------------------------------------------------------------------------- list


async def talk(desk: Desk, awb: str, *texts: str) -> None:
    conv_id = (await desk.row(awb))["id"]
    for text in texts:
        await desk.svc.handle_message(conv_id, text)


async def test_attention_first_then_chats_then_the_backlog(desk: Desk):
    old = desk.ndr(age_min=60 * 24 * 3)
    asked, quiet, booked = desk.ndr(), desk.ndr(), desk.ndr()
    await desk.ingestor.cycle()
    await talk(desk, asked["awb"], "I want to talk to a human")
    desk.now += timedelta(minutes=1)
    await talk(desk, booked["awb"], "tomorrow evening", "yes")
    body = await desk.list()
    assert [r["awb"] for r in body["rows"]] == [asked["awb"], booked["awb"], quiet["awb"], old["awb"]]
    first, second, _, last = body["rows"]
    assert first["attention"] and first["attention_reason"] == "customer_asked_human" and first["state"] == "HANDOFF"
    assert second["state"] == "RESOLVED" and second["outcome"] == "reattempt" and not second["attention"]
    assert last["state"] == "backlog" and last["id"].startswith("ndr-") and last["last_message"] == ""
    counts = {k: v for k, v in body["counts"].items() if v}
    assert counts == {"attention": 1, "HANDOFF": 1, "RESOLVED": 1, "AWAIT_INFO": 1, "backlog": 1}


async def test_filters_search_and_paging_on_2000_rows(desk: Desk):
    ndrs = [desk.ndr(age_min=60 * 24 * 2 + i, reason_code=None, language="unset") for i in range(2200)]
    ndrs.append(desk.ndr(age_min=5, language="ta"))
    await desk.ingestor.cycle()
    t0 = time.perf_counter()
    body = await desk.list()
    assert time.perf_counter() - t0 < 1.0
    assert body["total"] == body["all"] == 2201 and len(body["rows"]) == 50

    want = [n for n in ndrs if n["reason_code"] == "ADDRESS_ISSUE" and n["brand"] == ndrs[0]["brand"]]
    got: list[str] = []
    page = 1
    while rows := (await desk.list(reason="ADDRESS_ISSUE", brand=ndrs[0]["brand"], page=page, per_page=100))["rows"]:
        got += [r["awb"] for r in rows]
        page += 1
    assert len(got) == len(set(got)) and set(got) == {n["awb"] for n in want}

    tamil = await desk.list(language="ta")
    assert tamil["total"] == sum(n["customer"]["preferred_language"] == "ta" for n in ndrs)
    assert (await desk.list(state="AWAIT_INFO", language="ta"))["total"] == 1
    assert (await desk.list(state="backlog"))["total"] == 2200
    assert [r["awb"] for r in (await desk.list(q=f" {ndrs[7]['awb'].lower()} "))["rows"]] == [ndrs[7]["awb"]]
    assert (await desk.list(q="%"))["total"] == 0  # a wildcard is just a character

    options = (await desk.http.get("/api/ops/filters")).json()
    assert options["brand"] == sorted({n["brand"] for n in ndrs}) and "ta" in options["language"]
    assert (await desk.http.get("/api/ops/conversations", params={"state": "bogus"})).status_code == 422


async def test_eval_chats_of_other_keys_stay_apart(desk: Desk):
    mine = desk.ndr()
    await desk.ingestor.cycle()
    grader = desk.fake.create_tenant("grader")
    theirs = desk.ndr(tenant=grader)
    await desk.svc.start_conversation(grader.api_key, theirs["awb"])
    assert [r["awb"] for r in (await desk.list())["rows"]] == [mine["awb"]]
    assert (await desk.list(q=theirs["awb"]))["total"] == 0
    options = (await desk.http.get("/api/ops/filters")).json()
    assert [t["label"] for t in options["tenants"]][0] == "Live shipments" and len(options["tenants"]) == 2
    other = next(t["id"] for t in options["tenants"] if t["id"] != options["tenant"])
    rows = (await desk.list(tenant=other))["rows"]
    assert [r["awb"] for r in rows] == [theirs["awb"]] and rows[0]["test"]


# --------------------------------------------------------------------------- one shipment


async def test_detail_merges_our_events_with_the_tms_timeline(desk: Desk):
    ndr = desk.ndr()
    await desk.ingestor.cycle()
    await talk(desk, ndr["awb"], "tomorrow evening", "yes")
    body = await desk.detail(ndr["awb"])
    assert body["shipment"]["status"] == "REATTEMPT_SCHEDULED"
    assert body["shipment"]["next_attempt"] == {"date": "2026-12-24", "slot": "evening"}
    assert [m["from"] for m in body["messages"]] == ["bot", "customer", "bot", "customer", "bot"]
    types = [(e["source"], e["type"]) for e in body["timeline"]]
    assert types[0] == ("tms", "DELIVERY_FAILED")
    for step in (("agent", "NDR_INGESTED"), ("agent", "PROPOSED"), ("agent", "CONFIRMED"),
                 ("agent", "TMS_WRITE_OK"), ("tms", "REATTEMPT_SCHEDULED")):
        assert step in types
    times = [e["at"] for e in body["timeline"]]
    assert times == sorted(times) and all(t.endswith("Z") for t in times)
    assert body["tms"]["state"] == "ok"


async def test_the_tms_is_read_once_a_minute_and_again_after_a_write(desk: Desk):
    ndr = desk.ndr()
    await desk.ingestor.cycle()
    desk.shipment_reads()
    for _ in range(5):
        await desk.detail(ndr["awb"])
        desk.now += timedelta(seconds=3)
    assert desk.shipment_reads() == 1
    desk.now += timedelta(seconds=60)
    await desk.detail(ndr["awb"])
    assert desk.shipment_reads() == 1
    desk.now += timedelta(seconds=3)
    await talk(desk, ndr["awb"], "tomorrow evening", "yes")
    desk.shipment_reads()
    assert (await desk.detail(ndr["awb"]))["shipment"]["status"] == "REATTEMPT_SCHEDULED"
    assert desk.shipment_reads() == 1


async def test_the_page_works_while_the_tms_is_down(desk: Desk):
    ndr = desk.ndr()
    await desk.ingestor.cycle()
    desk.fake.error_rate = 1.0
    first = await desk.detail(ndr["awb"], tms=False)
    assert first["tms"]["state"] == "loading" and first["messages"]
    await desk.app.state.console.shipments.settle()
    body = await desk.detail(ndr["awb"], tms=False)
    assert body["tms"]["state"] == "unavailable" and body["shipment"]["status"] is None
    assert body["shipment"]["address"]["pincode"] and body["timeline"]
    desk.fake.error_rate = 0.0
    desk.now += timedelta(seconds=16)
    assert (await desk.detail(ndr["awb"]))["tms"]["state"] == "ok"


async def test_a_backlog_row_opens_and_becomes_the_conversation_once_contacted(desk: Desk):
    ndr = desk.ndr(age_min=60 * 24 * 3)
    await desk.ingestor.cycle()
    body = await desk.detail(ndr["awb"])
    assert body["contacted"] is False and body["state"] == "backlog" and body["messages"] == []
    conv_id, _ = await desk.svc.start_conversation(desk.tenant.api_key, ndr["awb"], channel="chat", source="demo")
    after = (await desk.http.get(f"/api/ops/conversations/{body['id']}")).json()
    assert after["id"] == conv_id and after["contacted"]
    for missing in ("nope", "ndr-99999", "ndr-99999999999999999999", "ndr-٣"):
        assert (await desk.http.get(f"/api/ops/conversations/{missing}")).status_code == 404


async def test_no_raw_phone_and_no_secret_leaves_the_server(desk: Desk):
    ndr = desk.ndr()
    await desk.ingestor.cycle()
    typed = "98765 43210"
    await talk(desk, ndr["awb"], f"call me on {typed}", "मेरा नंबर ९८७६५४३२१० है")
    async with desk.svc.engine.connect() as conn:
        conv = (await conn.execute(sa.select(db.conversations))).mappings().one()
        stored = (await conn.execute(sa.select(db.ndrs))).mappings().one()
    row = await desk.row(ndr["awb"])
    body = await desk.detail(ndr["awb"])
    text = str(row) + str(body)
    for secret in (ndr["customer"]["phone"], typed, "९८७६५४३२१०", stored["phone_enc"], stored["phone_hash"],
                   conv["chat_token"], desk.tenant.api_key):
        assert secret not in text
    assert "call me on 98••••••10" in text and body["shipment"]["phone"] == stored["phone_masked"]


def test_mask_phones_keeps_what_the_desk_needs():
    assert mask_phones({"a": ["Flat 302, pin 411021, +91 98765-43210"], "n": 5}) == {
        "a": ["Flat 302, pin 411021, 98••••••10"], "n": 5}
    assert "௯" not in mask_text("௯௮௭௬௫௪௩௨௧௦")


# --------------------------------------------------------------------------- the page


async def test_customer_text_is_sent_as_is_and_the_page_cannot_render_it_as_html(desk: Desk):
    ndr = desk.ndr()
    await desk.ingestor.cycle()
    attack = "<img src=x onerror=alert(1)><script>alert(2)</script>"
    await talk(desk, ndr["awb"], attack)
    body = await desk.detail(ndr["awb"])
    assert attack in [m["text"] for m in body["messages"]]
    for script in (WEB / "static").glob("*.js"):  # text nodes only: no way to turn a string into markup
        source = re.sub(r"/\*.*?\*/", "", script.read_text(), flags=re.S)
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|DOMParser|eval\(|srcdoc", source)
    for page in WEB.glob("*.html"):  # the CSP blocks inline code, so there must be none
        assert not re.search(r"<script(?![^>]*\bsrc=)|\son\w+=|<style|\sstyle=", page.read_text())
    for asset in ("console.js", "login.js", "console.css"):
        assert (await desk.http.get(f"/static/{asset}")).status_code == 200
