import pytest

from app.crypto import decrypt, encrypt, phone_hash
from app.safety import mask_for_llm, promise_violations


@pytest.mark.parametrize("text", [
    "We will give you a 20% discount", "Sure, I'll refund you tomorrow", "You get free delivery",
    "Haan hum discount denge", "Don't worry, we guarantee a refund", "I promise you cashback",
    "छूट मिलेगी, हम देंगे", "Here is a coupon for you",
])
def test_promises_are_caught(text):
    assert promise_violations(text)


@pytest.mark.parametrize("text", [
    "Sorry, I'm not able to offer discounts, refunds or freebies.",
    "I can't offer a discount. I can book another delivery attempt at the same price.",
    "Your delivery is booked for Thu, 24 Dec, evening.",
    "मैं छूट नहीं दे सकता।", "Maaf kijiye, main discount nahi de sakta.", "தள்ளுபடி வழங்க முடியாது.",
])
def test_declines_and_normal_text_pass(text):
    assert promise_violations(text) == []


def test_mask_for_llm_removes_names_numbers_and_contacts():
    text = "Kavya Sharma here, call 9167021521 or kavya@x.com, pin 411021, flat 302"
    out = mask_for_llm(text, names=("Kavya Sharma",))
    assert "Kavya" not in out and "Sharma" not in out
    assert not any(ch.isdigit() for ch in out)
    assert "kavya@x.com" not in out
    assert "<NAME>" in out and "<NUM>" in out


def test_crypto_round_trip_and_stable_phone_hash():
    token = encrypt("9167021521")
    assert token != "9167021521" and decrypt(token) == "9167021521"
    assert decrypt("garbage") is None
    assert phone_hash("+91 91670 21521") == phone_hash("9167021521") == phone_hash("09167021521")
