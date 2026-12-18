"""The agent loop, hand-written on purpose (no agent framework).

For each owner message:
 1. Stop if the owner has paused Chiefly (rule R11) or today's spending cap is reached.
 2. Load the ongoing conversation, its recent history, and the system prompt
    (with the owner's preferences; other memories only via `recall`).
 3. Call the main model with the tools, owner_id hidden from it.
 4. Check each tool call, add owner_id, call the right MCP server. Read-only calls
    in the same step run in parallel; anything that changes something runs in order.
 5. Repeat until the model answers in words, then return that reply.
 6. Anything proposed has already become a pending approval; the bot sends its card.

Limits (configs/agent.yaml): at most 8 model calls per message, a stop after 3
identical tool calls (a loop), a cost cap per message and per day, and a 30 s
timeout with 2 retries per model call. When something goes wrong the owner gets a
plain sentence, never a stack trace.

Every model call is recorded in `llm_calls` (tokens, cost, time). Logs hold only
counts and timings, never message text.
"""

import asyncio
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.config import AgentConfig
from agent.context import current_conversation, history, system_prompt
from agent.llm import LLM, LLMError, ModelReply, ToolCall, ToolResult
from agent.mcp_client import ServerTarget, Toolbox
from core import clock
from core.settings import get_settings
from db.models import LlmCall, Message, Owner

logger = logging.getLogger("chiefly.agent")

TRY_AGAIN = "I couldn't finish that; try again in a few minutes."
FAILURE_MESSAGES = {
    "timeout": TRY_AGAIN,
    "unavailable": TRY_AGAIN,
    "rate_limited": TRY_AGAIN,
    "daily_quota": "The AI model's free daily limit is used up. It resets at about 1:30 pm "
    "India time; please try again after that.",
    "setup": "My AI model isn't set up correctly (check LLM_API_KEY in .env).",
    "refused": "I couldn't answer that one. Could you say it another way?",
}
PAUSED = "Chiefly is paused, so I'm not doing anything right now."
LOOPING = "I kept repeating the same step, so I stopped. Could you rephrase the request?"
TOO_MANY_STEPS = TRY_AGAIN
COST_CAP = "That request was getting too expensive, so I stopped. Try a smaller request."
DAILY_CAP = "Today's spending limit for the AI model is reached. I'll be back tomorrow."
TOOL_RESULT_STORED_CHARS = 2000  # how much of each tool result is kept in the messages table

Outcome = Literal["answered", "paused", "limit", "error"]


@dataclass(frozen=True)
class AgentReply:
    text: str
    outcome: Outcome
    model_calls: int = 0
    tool_calls: int = 0


def india_midnight() -> datetime:
    return datetime.combine(clock.today(), datetime.min.time(), tzinfo=clock.IST)


class Agent:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        llm: LLM,
        servers: dict[str, ServerTarget],
        config: AgentConfig,
    ) -> None:
        self._sessions = sessions
        self._llm = llm
        self._servers = servers
        self._config = config

    async def handle(self, owner_id: int, text: str, channel: str = "telegram") -> AgentReply:
        started = time.monotonic()
        reply = await self._handle(owner_id, text, channel)
        logger.info(
            "Owner %d: %s after %d model call(s), %d tool call(s), %.1f s.",
            owner_id,
            reply.outcome,
            reply.model_calls,
            reply.tool_calls,
            time.monotonic() - started,
        )
        return reply

    async def _handle(self, owner_id: int, text: str, channel: str) -> AgentReply:
        config = self._config
        async with self._sessions() as session, session.begin():
            owner = await session.get(Owner, owner_id)
            if owner is None:
                raise ValueError(f"unknown owner {owner_id}")  # a bug in the caller
            if owner.paused:  # rule R11
                return AgentReply(PAUSED, "paused")
            if await self._spent_today(session, owner_id) >= get_settings().daily_spend_cap_inr:
                return AgentReply(DAILY_CAP, "limit")
            conversation = await current_conversation(session, owner_id, channel, config)
            earlier = await history(session, conversation, config.limits.history_messages)
            system = await system_prompt(session, owner, config)
            session.add(
                Message(
                    conversation_id=conversation.id,
                    role="owner",
                    content=text,
                    created_at=clock.now(),
                )
            )
            conversation_id = conversation.id

        model_calls = tool_calls = 0
        spent = 0.0
        seen: Counter[str] = Counter()

        async def finish(reply_text: str, outcome: Outcome) -> AgentReply:
            async with self._sessions() as session, session.begin():
                session.add(
                    Message(
                        conversation_id=conversation_id,
                        role="agent",
                        content=reply_text,
                        created_at=clock.now(),
                    )
                )
            return AgentReply(reply_text, outcome, model_calls, tool_calls)

        async with Toolbox(self._servers, config.limits.tool_result_max_chars) as toolbox:
            chat = self._llm.start(
                model=config.main_model,
                system=system,
                history=earlier,
                message=text,
                tools=toolbox.specs(),
            )
            while model_calls < config.limits.model_calls_per_message:
                if model_calls and await self._is_paused(owner_id):  # rule R11, mid-way too
                    return await finish(PAUSED, "paused")
                model_calls += 1
                try:
                    step = await chat.step()
                except LLMError as error:
                    await self._record(owner_id, conversation_id, chat.model, None, error)
                    logger.warning("Model call failed for owner %d: %s", owner_id, error.kind)
                    return await finish(FAILURE_MESSAGES[error.kind], "error")
                spent += await self._record(owner_id, conversation_id, step.model, step, None)

                if not step.tool_calls:
                    return await finish(
                        step.text or TRY_AGAIN, "answered" if step.text else "error"
                    )
                if spent >= config.limits.cost_cap_per_message_inr:
                    return await finish(COST_CAP, "limit")
                for call in step.tool_calls:
                    seen[json.dumps([call.name, call.args], sort_keys=True, default=str)] += 1
                if max(seen.values()) >= config.limits.identical_tool_calls:
                    return await finish(LOOPING, "limit")

                results = await self._run_tools(toolbox, step.tool_calls, owner_id)
                tool_calls += len(results)
                await self._store_tool_steps(conversation_id, results)
                chat.add_tool_results(results)
        return await finish(TOO_MANY_STEPS, "limit")

    async def _run_tools(
        self, toolbox: Toolbox, calls: list[ToolCall], owner_id: int
    ) -> list[ToolResult]:
        if all(toolbox.is_read_only(call.name) for call in calls):
            # Only reads: nothing depends on the order, so ask the servers at once.
            return list(await asyncio.gather(*(toolbox.call(c, owner_id) for c in calls)))
        return [await toolbox.call(call, owner_id) for call in calls]

    async def _store_tool_steps(self, conversation_id: object, results: list[ToolResult]) -> None:
        async with self._sessions() as session, session.begin():
            for result in results:
                session.add(
                    Message(
                        conversation_id=conversation_id,
                        role="tool",
                        tool_name=result.call.name,
                        tool_args=result.call.args,
                        tool_result=("ERROR: " if result.is_error else "")
                        + result.text[:TOOL_RESULT_STORED_CHARS],
                        created_at=clock.now(),
                    )
                )

    async def _record(
        self,
        owner_id: int,
        conversation_id: object,
        model: str,
        step: ModelReply | None,
        error: LLMError | None,
    ) -> float:
        """Save one model call's numbers; return its cost in rupees."""
        cost = 0.0
        if step is not None:
            cost = self._config.cost_inr(model, step.input_tokens, step.output_tokens)
        async with self._sessions() as session, session.begin():
            session.add(
                LlmCall(
                    owner_id=owner_id,
                    conversation_id=conversation_id,
                    purpose="chat",
                    model=model,
                    input_tokens=step.input_tokens if step else 0,
                    output_tokens=step.output_tokens if step else 0,
                    cost_inr=cost,
                    duration_ms=int(
                        1000 * (step.seconds if step else error.seconds if error else 0)
                    ),
                    attempts=step.attempts if step else error.attempts if error else 1,
                    outcome="ok" if step else error.kind if error else "unavailable",
                    created_at=clock.now(),
                )
            )
        return cost

    async def _spent_today(self, session: AsyncSession, owner_id: int) -> float:
        total = await session.scalar(
            select(func.coalesce(func.sum(LlmCall.cost_inr), 0.0)).where(
                LlmCall.owner_id == owner_id, LlmCall.created_at >= india_midnight()
            )
        )
        return float(total or 0.0)

    async def _is_paused(self, owner_id: int) -> bool:
        async with self._sessions() as session:
            return bool(await session.scalar(select(Owner.paused).where(Owner.id == owner_id)))
