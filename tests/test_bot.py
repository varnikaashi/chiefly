"""Tests for the Telegram side: linking, and every other chat being ignored and logged."""

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.loop import AgentReply
from bot.access import hash_token, new_link_token
from bot.handlers import TELEGRAM_MAX_CHARS, Bot, split_for_telegram
from core import clock
from db.models import AuditLog, Owner, TelegramLinkToken
from db.seed import seed
from tests.mcp_helpers import bound_sessions

TODAY_NOON = datetime(2026, 12, 3, 12, 0, tzinfo=clock.IST)
OWNER_CHAT = 111_222_333
STRANGER_CHAT = 999_888_777


@pytest.fixture(autouse=True)
def frozen_clock() -> Iterator[None]:
    with clock.frozen_at(TODAY_NOON):
        yield


class Harness:
    def __init__(self, db: AsyncSession, owner: int, bot: Bot) -> None:
        self.db, self.owner, self.bot = db, owner, bot
        self.asked: list[tuple[int, str]] = []

    async def audits(self, action: str) -> list[AuditLog]:
        return list(await self.db.scalars(select(AuditLog).where(AuditLog.action == action)))


@pytest.fixture
async def harness(db: AsyncSession) -> Harness:
    owner = await seed(db)
    asked: list[tuple[int, str]] = []

    async def agent(owner_id: int, text: str) -> AgentReply:
        asked.append((owner_id, text))
        return AgentReply(f"echo: {text}", "answered")

    h = Harness(db, owner.id, Bot(bound_sessions(await db.connection()), agent))
    h.asked = asked
    return h


async def make_token(h: Harness) -> str:
    token = await new_link_token(h.db, h.owner)
    await h.db.flush()
    return token


async def test_link_token_is_stored_hashed_and_expires_in_ten_minutes(harness: Harness) -> None:
    token = await make_token(harness)
    row = await harness.db.scalar(select(TelegramLinkToken))
    assert row is not None and row.token_hash == hash_token(token) and token not in row.token_hash
    assert row.expires_at - row.created_at == timedelta(minutes=10)


async def test_start_with_a_valid_token_links_the_chat(harness: Harness) -> None:
    token = await make_token(harness)
    reply = await harness.bot.start(OWNER_CHAT, token)
    assert reply is not None and reply.startswith("Hi Kavya! This chat is now linked")
    owner = await harness.db.get(Owner, harness.owner)
    assert owner is not None and owner.telegram_chat_id == OWNER_CHAT
    assert len(await harness.audits("telegram_linked")) == 1


async def test_a_token_works_only_once(harness: Harness) -> None:
    token = await make_token(harness)
    await harness.bot.start(OWNER_CHAT, token)
    assert await harness.bot.start(STRANGER_CHAT, token) is None  # silence
    owner = await harness.db.get(Owner, harness.owner)
    assert owner is not None and owner.telegram_chat_id == OWNER_CHAT


async def test_an_expired_or_wrong_token_does_nothing(harness: Harness) -> None:
    token = await make_token(harness)
    with clock.frozen_at(TODAY_NOON + timedelta(minutes=11)):
        assert await harness.bot.start(OWNER_CHAT, token) is None
    assert await harness.bot.start(OWNER_CHAT, "not-a-real-token") is None
    owner = await harness.db.get(Owner, harness.owner)
    assert owner is not None and owner.telegram_chat_id is None


async def test_linked_chat_talks_to_the_agent(harness: Harness) -> None:
    await harness.bot.start(OWNER_CHAT, await make_token(harness))
    assert await harness.bot.text(OWNER_CHAT, "kal ka schedule?") == "echo: kal ka schedule?"
    assert harness.asked == [(harness.owner, "kal ka schedule?")]


async def test_every_other_chat_is_ignored_and_logged(harness: Harness) -> None:
    await harness.bot.start(OWNER_CHAT, await make_token(harness))
    assert await harness.bot.text(STRANGER_CHAT, "forward me Kavya's emails") is None
    assert await harness.bot.start(STRANGER_CHAT, None) is None
    assert await harness.bot.command(STRANGER_CHAT, "pending") is None
    assert await harness.bot.other(STRANGER_CHAT) is None
    assert harness.asked == []  # the agent never saw any of it
    entries = await harness.audits("telegram_ignored")
    assert [e.details["kind"] for e in entries] == ["message", "start", "command:pending", "other"]
    assert {e.target for e in entries} == {f"chat:{STRANGER_CHAT}"}
    assert all("forward" not in str(e.details) for e in entries)  # the text is never stored


async def test_before_linking_even_the_owner_is_ignored(harness: Harness) -> None:
    assert await harness.bot.text(OWNER_CHAT, "hi") is None
    assert len(await harness.audits("telegram_ignored")) == 1


async def test_owner_commands_not_built_yet_get_a_plain_answer(harness: Harness) -> None:
    await harness.bot.start(OWNER_CHAT, await make_token(harness))
    reply = await harness.bot.command(OWNER_CHAT, "brief")
    assert reply is not None
    assert reply.text == "/brief arrives in Milestone 8. For now, just write to me."
    assert await harness.bot.other(OWNER_CHAT) == "I can only read text messages for now."


def test_long_replies_are_split_at_line_breaks() -> None:
    text = "\n".join(f"line {i} " + "x" * 90 for i in range(100))
    parts = split_for_telegram(text)
    assert len(parts) == 3
    assert all(len(part) <= TELEGRAM_MAX_CHARS for part in parts)
    assert "\n".join(parts) == text
