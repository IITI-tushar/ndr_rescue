"""PII masking for logs and anything sent to a third party.

Legal's rule: no customer phone numbers or addresses in third-party AI logs. We go further and keep
them out of our own logs too. `mask_text` is deliberately aggressive: a false positive costs a
slightly less useful log line; a false negative is a compliance incident.
"""

import logging
import re

# Indian mobiles with optional +91/91/0 prefix and any single space/hyphen between digits,
# e.g. +91 98765 43210, 98-7654-3210, 9876543210. Devanagari and Tamil digits count too (९८७६५४३२१०).
_PHONE = re.compile(r"(?<!\w)(?:\+?91[\s-]?|0)?[6-9६-९௬-௯](?:[\s-]?\d){9}(?!\w)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PINCODE = re.compile(r"(?<!\w)\d{6}(?!\w)")  # not inside AWBs like DLVX100000
# Bearer tokens / API keys that might end up in an exception message.
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")


def mask_phone(phone: str | None) -> str:
    """'9167021521' -> '91••••••21' (first two and last two digits kept for ops recognition)."""
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)[-10:]
    if len(digits) < 4:
        return "•" * len(digits)
    return f"{digits[:2]}{'•' * (len(digits) - 4)}{digits[-2:]}"


def mask_phones(value):
    """Mask only phone numbers, in a string or anywhere inside JSON-like data. For the console: the desk
    needs addresses and pincodes, but never a customer's number (customers type it into the chat)."""
    if isinstance(value, str):
        return _PHONE.sub(lambda m: mask_phone(m.group()), value)
    if isinstance(value, dict):
        return {k: mask_phones(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_phones(v) for v in value]
    return value


def mask_text(text: str) -> str:
    if not text:
        return text
    text = _BEARER.sub(r"\1<redacted>", text)
    text = _EMAIL.sub("<email>", text)
    text = _PHONE.sub("<phone>", text)
    text = _PINCODE.sub("<pin>", text)
    return text


class PIIMaskingFilter(logging.Filter):
    """Masks the fully formatted message of every record that passes through a handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # malformed format args: let logging report it as usual
            return True
        record.msg = mask_text(message)
        record.args = None
        return True


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(PIIMaskingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # httpx logs full URLs at INFO; keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)


# --------------------------------------------------------------------------- no promises

# A sentence that mentions money-off things is only allowed if it also says we *can't* do it.
_MONEY_WORDS = re.compile(
    r"discount|refund|cash\s?back|coupon|freebie|\bfree\b|% off|percent off|compensation|rebate|waive|"
    r"chhoot|छूट|रिफंड|कैशबैक|मुफ़्त|मुफ्त|मुफ़्त|தள்ளுபடி|இலவச|ரீஃபண்ட்|கேஷ்பேக்|பணத்தைத் திருப்பு",
    re.I,
)
_NEGATION = re.compile(
    r"n't\b|\bnot\b|\bno\b|\bnever\b|\bunable\b|\bcannot\b|\bcan not\b|nahi|nahin|\bna\b|"
    r"नहीं|नही|முடியாது|இல்லை|வழங்க முடியாது",
    re.I,
)
_HARD_PROMISE = re.compile(
    r"\b(?:we|i)\s*(?:will|'ll|shall)\s+(?:definitely|surely|certainly)?\s*(?:refund|compensate|waive)|"
    r"\bguarantee[sd]?\b|\bpromise[sd]?\b|100\s*% (?:sure|certain)|पक्का वादा|உறுதியாக வழங்",
    re.I,
)
_SENTENCES = re.compile(r"(?<=[.!?।])\s+")


def promise_violations(text: str) -> list[str]:
    """Sentences in an outbound message that promise (or could be read as promising) money off.

    Returns the offending sentences, empty when the text is safe. A sentence about discounts or
    refunds is fine only when it declines them ("I can't offer discounts").
    """
    bad: list[str] = []
    for sentence in _SENTENCES.split(text or ""):
        if _HARD_PROMISE.search(sentence):
            bad.append(sentence.strip())
        elif _MONEY_WORDS.search(sentence) and not _NEGATION.search(sentence):
            bad.append(sentence.strip())
    return bad


# --------------------------------------------------------------------------- LLM masking

_DIGIT_RUN = re.compile(r"\d[\d\s-]{2,}\d|\d{3,}")


def mask_for_llm(text: str, *, names: tuple[str, ...] = ()) -> str:
    """Strip everything personal from text before it can reach a third-party model.

    Phones, emails, pincodes and any run of 3+ digits become ``<NUM>``; the customer's name(s)
    become ``<NAME>``. Addresses are never sent at all (the caller must not pass them), this is the
    safety net for incidental PII inside a customer message.
    """
    out = mask_text(text or "")
    out = out.replace("<phone>", "<NUM>").replace("<pin>", "<NUM>").replace("<email>", "<EMAIL>")
    out = _DIGIT_RUN.sub("<NUM>", out)
    for name in names:
        for part in filter(lambda p: len(p) >= 2, re.split(r"\s+", name or "")):
            out = re.sub(re.escape(part), "<NAME>", out, flags=re.I)
    return out
