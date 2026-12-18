"""What the bot does with each Telegram update, kept apart from the Telegram library.

Each function takes plain values (chat ID, text) and returns the reply to send,
or None to stay silent, so the rules can be tested without Telegram:
- a chat that isn't linked gets no reply, and the attempt is audit-logged;
- "/start <token>" links the chat if the token is valid (else silence);
- text from the linked chat goes to the agent loop.
"""

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.loop import AgentReply
from bot.access import ignored, link_chat, owner_for_chat

# The agent, as the bot sees it: (owner_id, text) -> reply.
AgentHandler = Callable[[int, str], Awaitable[AgentReply]]

TELEGRAM_MAX_CHARS = 4096
NOT_YET = {
    "pause": "Milestone 5",
    "resume": "Milestone 5",
    "pending": "Milestone 5",
    "forget": "a later milestone",
    "followups": "Milestone 8",
    "brief": "Milestone 8",
}


class Bot:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], agent: AgentHandler) -> None:
        self._sessions = sessions
        self._agent = agent

    async def _owner_id(self, chat_id: int, kind: str) -> int | None:
        """The linked owner's ID, or None after logging the ignored update."""
        async with self._sessions() as session, session.begin():
            owner = await owner_for_chat(session, chat_id)
            if owner is None:
                session.add(ignored(chat_id, kind))
                return None
            return owner.id

    async def start(self, chat_id: int, token: str | None) -> str | None:
        if token:
            async with self._sessions() as session, session.begin():
                owner = await link_chat(session, token, chat_id)
                if owner is not None:
                    first = owner.name.split()[0]
                    return (
                        f"Hi {first}! This chat is now linked to Chiefly. Ask me about your "
                        "email, calendar, tasks or contacts, in English or Hinglish. I never "
                        "send anything without your approval."
                    )
                # Wrong, used or expired token: silence, unless this is already the owner.
        owner_id = await self._owner_id(chat_id, "start")
        if owner_id is None:
            return None
        return "Hi! This chat is already linked. What can I do for you?"

    async def text(self, chat_id: int, text: str) -> str | None:
        owner_id = await self._owner_id(chat_id, "message")
        if owner_id is None:
            return None
        return (await self._agent(owner_id, text)).text

    async def command(self, chat_id: int, name: str) -> str | None:
        owner_id = await self._owner_id(chat_id, f"command:{name[:30]}")
        if owner_id is None:
            return None
        if name in NOT_YET:
            return f"/{name} arrives in {NOT_YET[name]}. For now, just write to me."
        return "I don't know that command. Just write to me in plain words."

    async def other(self, chat_id: int) -> str | None:
        """Photos, voice notes, stickers...: Chiefly reads text only."""
        owner_id = await self._owner_id(chat_id, "other")
        if owner_id is None:
            return None
        return "I can only read text messages for now."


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
