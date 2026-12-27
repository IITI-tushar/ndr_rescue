"""Language handling: script + Hinglish detection, digit normalisation, opener language.

Languages: ``en``, ``hinglish`` (Hindi in Latin script), ``hi`` (Devanagari), ``ta`` (Tamil script).
"""

from __future__ import annotations

import re

LANGS = ("en", "hinglish", "hi", "ta")

# Devanagari and Tamil digits -> ASCII, so "४११०२१" and "௪௧௧௦௨௧" parse like "411021".
_DIGITS = str.maketrans(
    "०१२३४५६७८९" "௦௧௨௩௪௫௬௭௮௯" "０１２３４５６７８９", "0123456789" * 3
)
_TAMIL = re.compile(r"[\u0B80-\u0BFF]")
_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_LATIN_WORD = re.compile(r"[A-Za-z]+")

# Hinglish markers: romanised Hindi words that are not also common English words.
HINGLISH_MARKERS = frozenset("""
hai hain nahi nahin nhi kal parso parson aaj karo karna kar_do bhej bhejo bhejna chahiye chahie haan han
theek thik mein main_ghar ghar tha thi hoon hu kya jao jaao bhaiya bhai wapas paise paisa kaun kyun kyu
shaam sham subah subha dopahar dupahar band mat baar toh lunga lunga_ aur galat sahi accha acha batao
bata kijiye kijie dijiye dena de_do le_jao aapka aap tum tumhara mera meri maine mujhe hum ko ke paas
pehle phir abhi bekaar bakwas pagal dimaag khao rakhna milega milenge aayega aaya aaiye ayiye
""".split())
_AMBIGUOUS = {"main_ghar", "kar_do", "lunga_", "le_jao", "de_do", "ke", "ko", "main", "hu"}
HINGLISH_MARKERS = HINGLISH_MARKERS - _AMBIGUOUS

_NEUTRAL = re.compile(r"^[\W\d_]*(stop|ok|okay|yes|no|y|n|thanks|thank you|thx)?[\W\d_]*$", re.I)


def normalize_digits(text: str) -> str:
    return text.translate(_DIGITS)


def script_of(text: str) -> str | None:
    """'ta' / 'hi' if the text contains that script, else None."""
    text = normalize_digits(text)  # a message that is only Devanagari digits carries no script signal
    tamil = len(_TAMIL.findall(text))
    deva = len(_DEVANAGARI.findall(text))
    if tamil and tamil >= deva:
        return "ta"
    if deva:
        return "hi"
    return None


def detect_language(text: str, current: str = "en") -> str:
    """Language of one customer message. Keeps ``current`` when the text carries no signal
    ("STOP", digits only, emoji only, a lone "ok")."""
    script = script_of(text)
    if script:
        return script
    words = [w.lower() for w in _LATIN_WORD.findall(text)]
    if not words or _NEUTRAL.match(text.strip()):
        return current
    if any(w in HINGLISH_MARKERS for w in words):
        return "hinglish"
    if len(words) < 2:
        return current
    return "en"


def closest_language(lang: str, offered: tuple[str, ...] | list[str]) -> str:
    """``lang`` if the brand offers it, else the other way of writing Hindi, else English."""
    if lang in offered:
        return lang
    other = {"hi": "hinglish", "hinglish": "hi"}.get(lang)
    return other if other in offered else "en"


_CITY_LANG = {
    "chennai": "ta", "coimbatore": "ta",
    "delhi": "hinglish", "lucknow": "hinglish", "patna": "hinglish", "jaipur": "hinglish",
}


def opener_language(preferred: str | None, city: str | None) -> str:
    """1) the customer's preferred language, 2) else guess from the city, 3) else English."""
    if preferred:
        p = preferred.strip().lower()
        if p in ("hi", "hindi"):
            return "hi"
        if p in ("ta", "tamil"):
            return "ta"
        if p in ("hinglish",):
            return "hinglish"
        if p in ("en", "english"):
            return "en"
    return _CITY_LANG.get((city or "").strip().lower(), "en")
