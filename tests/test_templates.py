"""Template hygiene: complete in all languages, consistent placeholders, right script/language."""

from datetime import date

import pytest

from app.agent.lang import LANGS, detect_language
from app.agent.templates import T, fmt_date, fmt_fields, fmt_slot, placeholders, render

PARAMS = dict(name="Asha", brand="Mamaearth", item="Face wash", amount=499, first="Wed, 23 Dec", last="Sat, 26 Dec",
              date="Thu, 24 Dec", slot="evening (4–8 pm)", line1="Flat 302", landmark="SBI ATM", pincode="560038",
              city="Pune", fields="x", link="https://pay.example/x", support="Dellivery help desk", warn="")


def test_every_key_has_every_language():
    for key, langs in T.items():
        assert set(langs) == set(LANGS), key


def test_placeholders_match_across_languages():
    for key in T:
        sets = {lang: placeholders(key, lang) for lang in LANGS}
        assert len({frozenset(s) for s in sets.values()}) == 1, (key, sets)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("key", sorted(T))
def test_template_reads_as_its_language(key, lang):
    text = render(key, lang, **PARAMS)
    assert "{" not in text and "}" not in text
    # Strip the parts that are the same in every language, then check what is left.
    probe = text.replace(PARAMS["name"], "").replace(PARAMS["brand"], "").replace(PARAMS["item"], "")
    probe = probe.replace(PARAMS["link"], "").replace(PARAMS["support"], "")
    assert detect_language(probe, current="__none__") == lang, text


def test_absolute_dates_in_every_language():
    d = date(2026, 12, 24)
    assert fmt_date(d, "en") == "Thu, 24 Dec"
    assert fmt_date(d, "hinglish") == "Thu, 24 Dec"
    assert fmt_date(d, "hi") == "गुरुवार, 24 दिसंबर"
    assert fmt_date(d, "ta") == "வியாழன், 24 டிசம்பர்"
    assert fmt_slot("evening", "en") == "evening (4–8 pm)"
    assert fmt_fields(["line1", "pincode"], "en").endswith("and 6-digit pincode")


def test_missing_params_never_crash():
    assert render("confirm_reattempt", "en")  # no params at all
    assert render("confirm_reattempt", "klingon")  # unknown language falls back to English


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("key", sorted(T))
def test_no_template_promises_money_off(key, lang):
    from app.safety import promise_violations

    assert promise_violations(render(key, lang, **PARAMS)) == []
