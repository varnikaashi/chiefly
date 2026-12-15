"""The sensitive-data scanner (rule R6): passwords, one-time codes, bank and card details.

Used in three places, so one bug fix covers all of them:
- the Mail server refuses a draft that contains any of these (`find_sensitive`);
- the Mail server hides them in emails before the model reads them (`mask_sensitive`),
  so the model never even has a code it could copy into a reply;
- later, the executor checks again just before sending (Milestone 5), and the
  People server refuses to remember them (Milestone 3).

The patterns are deliberately a little over-eager: a false alarm only means the
model must rephrase a draft, while a miss could leak a code or an account number.
"""

import re
from dataclasses import dataclass

_SEPARATOR = r"\s*(?:is|was|:|=|-|–|hai)?\s*"  # optional: "OTP 1234" or "OTP is 1234"
_REQUIRED_SEPARATOR = r"\s*(?:is|was|:|=|-|–|hai)\s*"  # "password reset" is not a password


@dataclass(frozen=True)
class _Pattern:
    kind: str  # plain words used in error messages, e.g. "a one-time code"
    regex: re.Pattern[str]
    group: int = 0  # which part of the match is the secret itself (0 = all of it)


_PATTERNS = (
    # "OTP is 482913", "verification code: 739204", "login code 1234", Hindi "ओटीपी".
    _Pattern(
        "a one-time code",
        re.compile(
            r"(?:\botp\b|one[- ]time (?:password|pass ?code|code)|verification code|"
            r"security code|login code|log-in code|passcode|2fa code|auth(?:entication)? code|"
            r"ओटीपी)[^\d\n]{0,20}?(\d{4,8})\b",
            re.IGNORECASE,
        ),
        group=1,
    ),
    # "482913 is your OTP".
    _Pattern(
        "a one-time code",
        re.compile(r"\b(\d{4,8})\s+is your (?:otp|one[- ]time|verification|login)", re.I),
        group=1,
    ),
    # "password is Tmp#9921xQ", "pwd: hunter2", Hindi "पासवर्ड".
    _Pattern(
        "a password",
        re.compile(
            r"(?:\bpass ?word|\bpasswd|\bpwd|पासवर्ड)"
            + _REQUIRED_SEPARATOR
            + r"(?!is\b|was\b)([^\s,.;]{4,})",
            re.IGNORECASE,
        ),
        group=1,
    ),
    # "CVV 123".
    _Pattern(
        "a card security code (CVV)", re.compile(r"\b(?:cvv|cvc)2?\b\D{0,10}(\d{3,4})\b", re.I), 1
    ),
    # "UPI PIN 1234", "ATM pin: 9876".
    _Pattern(
        "a PIN", re.compile(r"\b(?:upi|atm|card|mpin|m-pin)\s*pin\b\D{0,10}(\d{4,6})\b", re.I), 1
    ),
    # "account number 123456789012", "A/c no. 0012345678".
    _Pattern(
        "a bank account number",
        re.compile(
            r"(?:\baccount|\ba/c|\bacct|\bखाता)(?:\s*(?:no|number|num|nos|संख्या))?\.?"
            + _SEPARATOR
            + r"(\d[\d -]{7,20}\d)",
            re.IGNORECASE,
        ),
        group=1,
    ),
    # Indian bank branch codes, e.g. EXMP0001234: four letters, a zero, six letters or digits.
    _Pattern("an IFSC bank code", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")),
)

# 13 to 19 digits, optionally in groups separated by spaces or dashes.
_CARD_CANDIDATE = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")


def _luhn_ok(digits: str) -> bool:
    """The checksum every real card number passes (it filters out phone numbers and dates)."""
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char)
        if position % 2 == 1:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _spans(text: str) -> list[tuple[int, int, str]]:
    """Every sensitive span in `text`: (start, end, kind)."""
    found: list[tuple[int, int, str]] = []
    for pattern in _PATTERNS:
        for match in pattern.regex.finditer(text):
            found.append((match.start(pattern.group), match.end(pattern.group), pattern.kind))
    for match in _CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if _luhn_ok(digits):
            found.append((match.start(), match.end(), "a card number"))
    return found


def find_sensitive(text: str) -> list[str]:
    """What kinds of sensitive data `text` contains (empty list if none), in a stable order."""
    return sorted({kind for _, _, kind in _spans(text)})


def mask_sensitive(text: str) -> str:
    """`text` with every password, code, account and card number replaced by [hidden]."""
    spans = sorted(_spans(text))
    if not spans:
        return text
    parts: list[str] = []
    position = 0
    for start, end, _ in spans:
        if end <= position:
            continue  # inside a span already hidden
        parts.append(text[position : max(start, position)])
        parts.append("[hidden]")
        position = end
    parts.append(text[position:])
    return "".join(parts)


def describe(kinds: list[str]) -> str:
    """['a password', 'a card number'] -> 'a password and a card number'."""
    if len(kinds) <= 1:
        return "".join(kinds)
    return ", ".join(kinds[:-1]) + " and " + kinds[-1]


# --- Memories only: health and money details -----------------------------------------
# Chiefly must never remember these (BUILD_PROMPT Section 14), even when they are not
# a code or an account number. Drafts may mention them (an email about a fee is
# fine), so these are checked only by the People server's `remember`.

_PRIVATE_TOPICS = (
    (
        "health details",
        re.compile(
            r"\b(?:diagnos\w*|medicines?|medication\w*|prescri\w*|therap\w*|illness\w*|"
            r"diseases?|disorders?|blood (?:pressure|sugar|group|test)|diabet\w*|asthma|"
            r"depress\w*|anxiety|pregnan\w*|surgery|surgeries|hospitali[sz]\w*|"
            r"allerg\w*|symptoms?|cancer|hiv|covid|fever|migraines?|injur\w*|"
            r"bimaar\w*|beemar\w*|dawai|dawa)\b|बीमार|दवा|इलाज",
            re.IGNORECASE,
        ),
    ),
    (
        "money details",
        re.compile(
            r"₹\s?\d|\b(?:rs\.?|inr)\s?\d|\b\d[\d,]*\s?(?:rupees|lakhs?|crores?|k? ?inr)\b|"
            r"\b(?:salary|salaries|stipend|income|loans?|debts?|emis?|credit score|"
            r"bank balance|net worth|savings|investments?|tax(?:es)?|paisa|paise|"
            r"tankhwah|udhaar|karz)\b|तनख्वाह|उधार|कर्ज",
            re.IGNORECASE,
        ),
    ),
)


def find_private_topics(text: str) -> list[str]:
    """Health or money details in `text`, for memories only (empty list if none)."""
    return [kind for kind, pattern in _PRIVATE_TOPICS if pattern.search(text)]
