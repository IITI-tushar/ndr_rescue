"""Per-brand rules: the file, and what the bot does differently."""

from __future__ import annotations

import json
from datetime import date

import pytest
from conftest import Desk

from app import brands
from app.agent import engine
from app.agent.lang import LANGS, closest_language, detect_language
from app.agent.templates import _GREETING, FORMAL, T, placeholders, render
from app.safety import promise_violations
from evals.run import load_cases

STRICT = "Strict Demo Brand"
FILE = """
defaults: {tone: friendly, allowed_actions: [reattempt, address_update, prepaid, rto], languages: [en, hi], support: Help}
brands:
  Quiet: {tone: formal}
  Odd: %s
"""


def test_no_real_brand_is_limited():
    """The client asked for no limits. One added by accident would cost real rescues."""
    real = {c.get("brand") for c in load_cases("samples")} | {
        "The Souled Store", "Bombay Shaving Co", "boAt", "Lenskart Lite", "Sugar Cosmetics", "Snitch", "Wakefit",
        "Bewakoof", "Plum", "Mamaearth"}
    for name in real:
        rules = brands.rules_for(name)
        assert rules.allowed == engine.ALL_ACTIONS and set(rules.languages) == set(LANGS), name
    assert STRICT not in real


def test_a_brand_inherits_what_it_does_not_set():
    defaults, by_name = brands.parse(FILE % "{support: Someone}")
    assert by_name["Quiet"].tone == "formal" and by_name["Quiet"].languages == defaults.languages
    assert by_name["Odd"].support == "Someone" and by_name["Odd"].tone == "friendly"
    assert brands.rules_for(" lenskart LITE ").tone == "formal" and brands.rules_for(None).tone == "friendly"


@pytest.mark.parametrize("odd", ["{tone: funny}", "{allowed_actions: [reattempt, refund, address_update]}", "{languages: [hi]}",
                                 "{allowed_actions: [prepaid]}", "{languages: [en, fr]}", "{tne: formal}"])
def test_a_mistake_in_the_file_is_an_error(odd):
    with pytest.raises(ValueError, match="Odd"):
        brands.parse(FILE % odd)


def test_closest_language():
    assert closest_language("ta", ["en", "hi"]) == "en"
    assert closest_language("hinglish", ["en", "hi"]) == "hi" and closest_language("hi", ["en", "hinglish"]) == "hinglish"
    assert closest_language("ta", LANGS) == "ta"


@pytest.mark.parametrize("lang", LANGS)
def test_formal_texts_are_as_safe_as_the_normal_ones(lang):
    greeting, formal = _GREETING[lang]
    assert sum(langs[lang].startswith(greeting) for langs in T.values()) >= 8  # the swap still finds them
    assert render("reminder", lang, tone="formal", name="Asha").startswith(formal.format(name="Asha"))
    params = dict(date="Thu, 24 Dec", slot="evening", options="x")
    for key, langs in FORMAL.items():
        assert set(langs) == set(LANGS)
        assert {p for p in placeholders(key, lang)} == {p for p in ("date", "slot", "options") if f"{{{p}}}" in langs[lang]}
        text = render(key, lang, tone="formal", **params)
        assert detect_language(text, current="?") == lang and promise_violations(text) == []


async def start(desk: Desk, reason: str, language: str = "en", brand: str | None = STRICT) -> dict:
    r = await desk.http.post("/api/ops/demo/chats", json={"reason": reason, "language": language, "brand": brand})
    assert r.status_code == 200, r.text
    return r.json()


async def read(desk: Desk, chat: dict) -> dict:
    return (await desk.http.get(f"/api/ops/conversations/{chat['id']}")).json()


@pytest.mark.parametrize("reason, words", [("COD_NOT_READY", ("online",)), ("CUSTOMER_REFUSED", ("return",))])
async def test_a_switched_off_action_is_neither_offered_nor_done(desk: Desk, reason: str, words: tuple):
    chat = await start(desk, reason)
    ask = {"COD_NOT_READY": "Send me a UPI link", "CUSTOMER_REFUSED": "I don't want it, return it"}[reason]
    for text in ("who won the match?", "give me a discount", "hmm hmm hmm"):
        await desk.http.post(f"/api{chat['chat_url']}/messages", json={"text": text})
    said = " ".join(m["text"] for m in (await read(desk, chat))["messages"] if m["from"] == "bot").lower()
    assert not any(w in said for w in words), said
    await desk.http.post(f"/api{chat['chat_url']}/messages", json={"text": ask})
    body = await read(desk, chat)
    assert body["state"] == "HANDOFF" and body["attention_reason"].startswith("action_not_allowed:")
    assert body["outcome"] is None and "only through the desk" in body["shipment"]["brand_rules"]


async def test_a_language_the_brand_does_not_offer_is_understood_but_not_spoken(desk: Desk):
    chat = await start(desk, "CUSTOMER_NOT_REACHABLE", "ta")
    first = (await read(desk, chat))["messages"][0]["text"]
    assert first.startswith("Dear ")
    r = await desk.http.post(f"/api{chat['chat_url']}/messages", json={"text": "நாளை மாலை"})
    assert "24 Dec" in r.json()["messages"][-1]["text"]
    r = await desk.http.post(f"/api{chat['chat_url']}/messages", json={"text": "haan theek hai"})
    assert detect_language(r.json()["messages"][-1]["text"]) == "hi"
    assert (await read(desk, chat))["outcome"] == "reattempt"


async def test_the_demo_offers_the_configured_brands_only(desk: Desk):
    assert set((await desk.http.get("/api/ops/brands")).json()) == set(brands.configured())
    assert (await start(desk, "COD_NOT_READY", brand=None))["id"]
    r = await desk.http.post("/api/ops/demo/chats", json={"reason": "COD_NOT_READY", "language": "en", "brand": "Nike"})
    assert r.status_code == 422


def test_old_chats_without_brand_rules_still_load():
    ctx = engine.Ctx(reason="COD_NOT_READY", today=date(2026, 12, 23)).to_json()
    for name in ("tone", "languages", "call"):
        del ctx[name]
    back = engine.Ctx.from_json(json.loads(json.dumps(ctx)), today=date(2026, 12, 23), now_hour=12)
    assert (back.tone, back.call, len(back.languages)) == ("friendly", "", 4)
