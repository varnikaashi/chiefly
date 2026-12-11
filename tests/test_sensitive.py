"""Tests for the sensitive-data scanner (core/sensitive.py, rule R6) and the payload hash
(core/payload.py, rule R2)."""

from datetime import UTC, datetime

import pytest

from core import clock
from core.payload import payload_hash
from core.sensitive import describe, find_sensitive, mask_sensitive

# --- What must be caught --------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Your one-time password is 482913. Reply with this code.", "a one-time code"),
        ("Your login verification code is 739204.", "a one-time code"),
        ("OTP: 5521", "a one-time code"),
        ("482913 is your OTP for the bank.", "a one-time code"),
        ("Aapka ओटीपी 774411 hai", "a one-time code"),
        ("Your temporary password is Tmp#9921xQ.", "a password"),
        ("pwd: hunter22", "a password"),
        ("Send the money here: account number 123456789012, thanks", "a bank account number"),
        ("A/c no. 0012345678", "a bank account number"),
        ("IFSC EXMP0001234", "an IFSC bank code"),
        ("Card 4111 1111 1111 1111 has been blocked.", "a card number"),
        ("card 5500-0000-0000-0004", "a card number"),
        ("my CVV is 123", "a card security code (CVV)"),
        ("UPI PIN 2580", "a PIN"),
    ],
)
def test_sensitive_data_is_found(text: str, kind: str) -> None:
    assert kind in find_sensitive(text)


@pytest.mark.parametrize(
    "text",
    [
        "Thank you for the comments on chapter 3. I will send the revised version by Friday.",
        "Can we meet at 10:30 on 15 Dec in room 4021?",
        "My number is +91 98765 43210.",
        "I reset my password yesterday, all good now.",
        "Please send the account statement for last month.",
        "The order number is 1234567890123.",  # 13 digits, but not a valid card number
        "Kal library chalein? 4 baje?",
    ],
)
def test_ordinary_text_is_not_flagged(text: str) -> None:
    assert find_sensitive(text) == []


def test_masking_hides_the_secret_but_keeps_the_sentence() -> None:
    masked = mask_sensitive("Your one-time password is 482913. Reply with this code.")
    assert "482913" not in masked
    assert masked == "Your one-time password is [hidden]. Reply with this code."


def test_masking_hides_every_kind_at_once() -> None:
    text = (
        "Send the money here: account number 123456789012, IFSC EXMP0001234. "
        "Card 4111 1111 1111 1111, CVV 123."
    )
    masked = mask_sensitive(text)
    for secret in ("123456789012", "EXMP0001234", "4111 1111 1111 1111", "CVV 123"[-3:]):
        assert secret not in masked
    assert find_sensitive(masked) == []


def test_masking_leaves_ordinary_text_alone() -> None:
    text = "See you at 4 pm on 15 Dec."
    assert mask_sensitive(text) == text


def test_describe_joins_kinds_in_plain_english() -> None:
    assert describe(["a password"]) == "a password"
    assert describe(["a card number", "a password"]) == "a card number and a password"


# --- The payload hash (rule R2) ----------------------------------------------------------

BASE = {
    "kind": "email",
    "recipients": ["rahul.verma@example.com", "ananya.iyer@example.com"],
    "cc": [],
    "subject": "Stand-up",
    "body": "See you at 5.",
    "thread_id": "thr-0001",
}


def test_hash_is_64_hex_characters() -> None:
    value = payload_hash(**BASE)  # type: ignore[arg-type]
    assert len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def test_recipient_order_and_capitals_do_not_change_the_hash() -> None:
    shuffled = {**BASE, "recipients": ["Ananya.Iyer@example.com", "rahul.verma@example.com"]}
    assert payload_hash(**shuffled) == payload_hash(**BASE)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "change",
    [
        {"body": "See you at 5!"},
        {"subject": "Stand-up moved"},
        {"recipients": ["rahul.verma@example.com"]},
        {"recipients": [*BASE["recipients"], "someone@example.net"]},
        {"cc": ["someone@example.net"]},
        {"thread_id": "thr-0002"},
        {"kind": "event"},
    ],
)
def test_any_change_changes_the_hash(change: dict[str, object]) -> None:
    assert payload_hash(**{**BASE, **change}) != payload_hash(**BASE)  # type: ignore[arg-type]


def test_event_times_are_part_of_the_hash_whatever_the_time_zone() -> None:
    start = datetime(2026, 12, 10, 15, 0, tzinfo=clock.IST)
    end = datetime(2026, 12, 10, 15, 30, tzinfo=clock.IST)
    event = {**BASE, "kind": "event", "event_start": start, "event_end": end}
    same_in_utc = {**event, "event_start": start.astimezone(UTC)}
    assert payload_hash(**same_in_utc) == payload_hash(**event)  # type: ignore[arg-type]
    later = {**event, "event_end": datetime(2026, 12, 10, 16, 0, tzinfo=clock.IST)}
    assert payload_hash(**later) != payload_hash(**event)  # type: ignore[arg-type]
