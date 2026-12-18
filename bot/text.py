"""Telegram text limits, shared by the handlers and the approval cards."""

import html
import re

TELEGRAM_MAX_CHARS = 4096
TAG = re.compile(r"<[^>]+>")


def visible_length(telegram_html: str) -> int:
    """How many characters Telegram counts for an HTML message (tags and escapes removed)."""
    return len(html.unescape(TAG.sub("", telegram_html)))


def split_for_telegram(text: str) -> list[str]:
    """Telegram messages hold at most 4,096 characters: split long replies at line breaks."""
    parts: list[str] = []
    while len(text) > TELEGRAM_MAX_CHARS:
        cut = text.rfind("\n", 0, TELEGRAM_MAX_CHARS)
        if cut <= 0:
            cut = TELEGRAM_MAX_CHARS
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts
