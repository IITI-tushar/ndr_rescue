"""Per-brand rules: tone, what the bot may do by itself, languages. Read once from ``brands.yaml``.

A mistake in the file stops the app at startup (and fails the tests) instead of surprising a customer.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.agent.engine import ALL_ACTIONS
from app.agent.lang import LANGS
from app.agent.templates import TONES

FILE = Path(__file__).with_name("brands.yaml")
ALWAYS = frozenset({"reattempt", "address_update"})  # every first message asks for one of these
_FIELDS = {"tone", "allowed_actions", "languages", "support"}


@dataclass(frozen=True)
class Brand:
    tone: str
    allowed: frozenset[str]
    languages: tuple[str, ...]
    support: str

    def describe(self) -> str:
        """One line for the desk."""
        off = [name for action, name in (("prepaid", "online payment"), ("rto", "returns")) if action not in self.allowed]
        parts = [f"{self.tone.capitalize()} tone"]
        parts.append(f"{' and '.join(off)} only through the desk" if off else "all actions")
        parts.append("all languages" if set(self.languages) == set(LANGS) else f"only {', '.join(self.languages)}")
        return ", ".join(parts)


def _brand(name: str, raw: dict[str, Any]) -> Brand:
    allowed, languages = frozenset(raw["allowed_actions"]), tuple(raw["languages"])
    for wrong, what in ((set(raw) - _FIELDS, "unknown setting"), (allowed - ALL_ACTIONS, "unknown action"),
                        (ALWAYS - allowed, "action that cannot be switched off"),
                        (set(languages) - set(LANGS), "unknown language"), ({"en"} - set(languages), "missing language"),
                        ({raw["tone"]} - set(TONES), "unknown tone")):
        if wrong:
            raise ValueError(f"brands.yaml, {name}: {what} {sorted(wrong)}")
    return Brand(tone=raw["tone"], allowed=allowed, languages=languages, support=str(raw["support"]))


def parse(text: str) -> tuple[Brand, dict[str, Brand]]:
    """Returns (defaults, brands by name)."""
    data = yaml.safe_load(text)
    defaults = data["defaults"]
    return _brand("defaults", defaults), {
        name: _brand(name, {**defaults, **(raw or {})}) for name, raw in (data.get("brands") or {}).items()}


@lru_cache
def _load() -> tuple[Brand, dict[str, Brand]]:
    return parse(FILE.read_text(encoding="utf-8"))


def configured() -> dict[str, Brand]:
    return _load()[1]


def rules_for(name: str | None) -> Brand:
    defaults, brands = _load()
    wanted = (name or "").strip().casefold()
    return next((b for n, b in brands.items() if n.casefold() == wanted), defaults)
