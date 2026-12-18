"""What the model is given with each owner message: the system prompt and recent history.

Memory, the way the owner asked (Milestone 4): their PREFERENCES are short and
few, so they are read straight from the database into every system prompt, which
needs no embedding request. Everything else (facts about people and projects)
is searched with the `recall` tool only when the model decides it is needed.
That keeps Voyage within its free limit of 3 requests a minute.
"""

from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.config import AgentConfig
from agent.llm import HistoryTurn
from core import clock
from db.models import Conversation, Memory, Message, Owner
from servers.common import clock_time, indian_date


def load_prompt(version: str) -> str:
    return Path("prompts", f"{version}.md").read_text(encoding="utf-8")


async def preferences(session: AsyncSession, owner_id: int, limit: int) -> list[str]:
    rows = await session.scalars(
        select(Memory.text)
        .where(Memory.owner_id == owner_id, Memory.kind == "preference")
        .order_by(Memory.created_at.desc(), Memory.id.desc())
        .limit(limit)
    )
    return list(rows)


async def system_prompt(session: AsyncSession, owner: Owner, config: AgentConfig) -> str:
    now = clock.now()
    saved = await preferences(session, owner.id, config.limits.preferences_in_prompt)
    values = {
        "owner_name": owner.name,
        "owner_first_name": owner.name.split()[0],
        "today": f"{now.astimezone(clock.IST):%A}, {indian_date(now)}",
        "now": clock_time(now.astimezone(clock.IST)),
        "working_hours": f"{clock_time(owner.working_hours_start)} to "
        f"{clock_time(owner.working_hours_end)}",
        "preferences": "\n".join(f"- {text}" for text in saved) or "- (none saved yet)",
    }
    return load_prompt(config.prompt_version).format_map(values)


async def current_conversation(
    session: AsyncSession, owner_id: int, channel: str, config: AgentConfig
) -> Conversation:
    """The owner's ongoing chat on this channel; a new one after a long quiet gap."""
    now = clock.now()
    conversation = await session.scalar(
        select(Conversation)
        .where(
            Conversation.owner_id == owner_id,
            Conversation.channel == channel,
            Conversation.status == "active",
        )
        .order_by(Conversation.started_at.desc())
        .limit(1)
    )
    if conversation is not None:
        last = await session.scalar(
            select(Message.created_at)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.id.desc())
            .limit(1)
        )
        quiet = now - (last or conversation.started_at)
        if quiet < timedelta(hours=config.limits.new_conversation_after_hours):
            return conversation
        conversation.status = "closed"
        conversation.ended_at = now
    conversation = Conversation(
        owner_id=owner_id, channel=channel, started_at=now, config_version=config.version()
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def history(
    session: AsyncSession, conversation: Conversation, limit: int
) -> list[HistoryTurn]:
    """The last owner and agent messages, oldest first (tool steps are left out)."""
    rows = list(
        await session.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation.id,
                Message.role.in_(("owner", "agent")),
                Message.content.is_not(None),
            )
            .order_by(Message.id.desc())
            .limit(limit)
        )
    )
    turns = [
        HistoryTurn("owner" if row.role == "owner" else "agent", row.content or "")
        for row in reversed(rows)
    ]
    # The model expects the chat to start with the owner.
    while turns and turns[0].role != "owner":
        turns.pop(0)
    return turns
