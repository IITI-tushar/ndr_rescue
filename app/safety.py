"""PII masking for logs and anything sent to a third party.

Legal's rule: no customer phone numbers or addresses in third-party AI logs. We go further and keep
them out of our own logs too. `mask_text` is deliberately aggressive: a false positive costs a
slightly less useful log line; a false negative is a compliance incident.
"""

import logging
import re

# Indian mobiles with optional +91/91/0 prefix and any single space/hyphen between digits,
# e.g. +91 98765 43210, 98-7654-3210, 9876543210.
_PHONE = re.compile(r"(?<!\w)(?:\+?91[\s-]?|0)?[6-9](?:[\s-]?\d){9}(?!\w)")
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
