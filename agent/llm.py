"""Talking to the AI model: one interface, and the Gemini implementation.

The agent loop only sees `LLM` and `ChatSession`, so the provider can be swapped
by config (AgentCI will use a scripted fake). A `ChatSession` is one owner
message being answered: the model is called again after each round of tool
results, until it answers in words.

Why the official Gemini SDK (google-genai) and not plain HTTP: Gemini 3 models
attach "thought signatures" to tool calls and refuse the next request unless
they are sent back exactly. The SDK keeps them when the model's whole reply is
added to the history, which is what `GeminiSession` does.

Nothing here logs message text: only model names, token counts and timings.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from google import genai
from google.genai import errors, types

from agent.config import AgentConfig
from core.ratelimit import MinuteLimiter

logger = logging.getLogger("chiefly.llm")

RETRY_WAITS_SECONDS = (2.0, 6.0)


@dataclass(frozen=True)
class ToolSpec:
    """A tool as the model sees it (owner_id already removed)."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema


@dataclass(frozen=True)
class ToolCall:
    call_id: str | None
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    call: ToolCall
    text: str
    is_error: bool


@dataclass(frozen=True)
class HistoryTurn:
    role: Literal["owner", "agent"]
    text: str


@dataclass(frozen=True)
class ModelReply:
    text: str  # words for the owner ("" while the model is still calling tools)
    tool_calls: list[ToolCall]
    model: str
    input_tokens: int
    output_tokens: int  # includes thinking tokens: they are billed as output
    seconds: float
    attempts: int = 1


@dataclass
class LLMError(Exception):
    """The model could not answer. `kind` decides what the owner is told."""

    kind: Literal["timeout", "rate_limited", "daily_quota", "unavailable", "refused", "setup"]
    detail: str = ""
    attempts: int = 1
    seconds: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.kind}: {self.detail}"


class ChatSession(Protocol):
    model: str

    async def step(self) -> ModelReply:
        """Call the model with everything so far. Raises LLMError."""
        ...

    def add_tool_results(self, results: list[ToolResult]) -> None: ...


class LLM(Protocol):
    def start(
        self,
        *,
        model: str,
        system: str,
        history: list[HistoryTurn],
        message: str,
        tools: list[ToolSpec],
    ) -> ChatSession: ...


# --- Gemini -------------------------------------------------------------------------------


class GeminiLLM:
    def __init__(self, api_key: str, config: AgentConfig) -> None:
        self._client = genai.Client(api_key=api_key)
        self._config = config
        self._limiter = MinuteLimiter(config.limits.model_requests_per_minute)

    def start(
        self,
        *,
        model: str,
        system: str,
        history: list[HistoryTurn],
        message: str,
        tools: list[ToolSpec],
    ) -> "GeminiSession":
        contents = [
            types.Content(
                role="user" if turn.role == "owner" else "model",
                parts=[types.Part(text=turn.text)],
            )
            for turn in history
        ]
        contents.append(types.Content(role="user", parts=[types.Part(text=message)]))
        config = types.GenerateContentConfig(
            system_instruction=system,
            tools=[
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=tool.name,
                            description=tool.description,
                            parameters_json_schema=tool.parameters,
                        )
                        for tool in tools
                    ]
                )
            ]
            if tools
            else None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel(self._config.thinking_level.upper())
            ),
        )
        return GeminiSession(self._client, self._config, self._limiter, model, contents, config)


class GeminiSession:
    def __init__(
        self,
        client: genai.Client,
        config: AgentConfig,
        limiter: MinuteLimiter,
        model: str,
        contents: list[types.Content],
        request_config: types.GenerateContentConfig,
    ) -> None:
        self.model = model
        self._client = client
        self._config = config
        self._limiter = limiter
        self._contents = contents
        self._request_config = request_config

    async def step(self) -> ModelReply:
        limits = self._config.limits
        started = time.monotonic()
        last: LLMError | None = None
        for attempt in range(limits.model_retries + 1):
            if not await self._limiter.acquire(max_wait_seconds=limits.model_timeout_seconds):
                last = LLMError("rate_limited", "our own per-minute brake", attempt + 1)
            else:
                try:
                    response = await asyncio.wait_for(
                        self._client.aio.models.generate_content(
                            model=self.model, contents=self._contents, config=self._request_config
                        ),
                        timeout=limits.model_timeout_seconds,
                    )
                    return self._reply(response, attempt + 1, time.monotonic() - started)
                except TimeoutError:
                    last = LLMError("timeout", f"no answer in {limits.model_timeout_seconds}s")
                except errors.APIError as error:
                    last = classify(error)
                    if last.kind in ("daily_quota", "refused", "setup"):
                        break  # retrying cannot help
            if attempt < limits.model_retries:
                await asyncio.sleep(RETRY_WAITS_SECONDS[min(attempt, len(RETRY_WAITS_SECONDS) - 1)])
        if last is None:  # unreachable: the loop ran at least once
            last = LLMError("unavailable", "no attempt was made")
        last.attempts = limits.model_retries + 1
        last.seconds = time.monotonic() - started
        raise last

    def _reply(
        self, response: types.GenerateContentResponse, attempts: int, seconds: float
    ) -> ModelReply:
        usage = response.usage_metadata
        input_tokens = (usage.prompt_token_count or 0) if usage else 0
        output_tokens = (
            ((usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0))
            if usage
            else 0
        )
        candidate = response.candidates[0] if response.candidates else None
        if candidate is None or candidate.content is None:
            reason = candidate.finish_reason if candidate else response.prompt_feedback
            raise LLMError("refused", f"no answer ({reason})", attempts, seconds)
        # Keep the model's whole reply (thought signatures included) for the next step.
        self._contents.append(candidate.content)
        parts = candidate.content.parts or []
        calls = [
            ToolCall(
                call_id=part.function_call.id,
                name=part.function_call.name or "",
                args=dict(part.function_call.args or {}),
            )
            for part in parts
            if part.function_call is not None
        ]
        text = "".join(part.text for part in parts if part.text and not part.thought).strip()
        return ModelReply(text, calls, self.model, input_tokens, output_tokens, seconds, attempts)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        self._contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_function_response(
                        name=result.call.name,
                        id=result.call.call_id,
                        response={"error" if result.is_error else "result": result.text},
                    )
                    for result in results
                ],
            )
        )


def classify(error: errors.APIError) -> LLMError:
    """Sort a Gemini error into what the owner should be told."""
    text = f"{error.status} {error.message} {error.details}"
    if error.code == 429:
        daily = "PerDay" in text or "per day" in text.lower() or "daily" in text.lower()
        return LLMError("daily_quota" if daily else "rate_limited", f"HTTP 429 {error.status}")
    if error.code in (401, 403):
        return LLMError("setup", f"HTTP {error.code} {error.status}: check LLM_API_KEY")
    if error.code == 400:
        return LLMError("refused", f"HTTP 400 {error.status}: {error.message}")
    return LLMError("unavailable", f"HTTP {error.code} {error.status}")


def get_llm(config: AgentConfig) -> LLM:
    from core.settings import get_settings

    key = get_settings().llm_api_key
    if key is None or not key.get_secret_value():
        raise LLMError("setup", "LLM_API_KEY is not set in .env")
    return GeminiLLM(key.get_secret_value(), config)
