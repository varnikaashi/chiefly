"""Tests for the Gemini adapter, with a pretend Gemini client (no network, no key).

The key point: the model's whole reply, thought signature included, is kept in
the history, and tool results go back with the call's ID. Gemini 3 refuses the
next request otherwise.
"""

from typing import Any

import pytest
from google.genai import errors, types

from agent.config import get_config
from agent.llm import GeminiLLM, LLMError, ToolCall, ToolResult, ToolSpec, classify

SIGNATURE = b"opaque-thought-signature"


class FakeModels:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.requests: list[list[types.Content]] = []

    async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.requests.append(list(contents))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def response(*parts: types.Part, prompt: int = 50, out: int = 10, thoughts: int = 5) -> Any:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt, candidates_token_count=out, thoughts_token_count=thoughts
        ),
    )


def gemini(responses: list[Any]) -> tuple[GeminiLLM, FakeModels]:
    llm = GeminiLLM("not-a-real-key", get_config())
    models = FakeModels(responses)
    llm._client = type("C", (), {"aio": type("A", (), {"models": models})()})()
    return llm, models


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(seconds: float) -> None:
        return None

    monkeypatch.setattr("agent.llm.asyncio.sleep", instant)


TOOLS = [ToolSpec("list_tasks", "List tasks.", {"type": "object", "properties": {}})]


async def test_tool_call_round_trip_keeps_the_thought_signature() -> None:
    call_part = types.Part(
        function_call=types.FunctionCall(id="fc-1", name="list_tasks", args={}),
        thought_signature=SIGNATURE,
    )
    llm, models = gemini([response(call_part), response(types.Part(text="You have 8 tasks."))])
    chat = llm.start(
        model="gemini-3.8-flash", system="sys", history=[], message="tasks?", tools=TOOLS
    )

    first = await chat.step()
    assert first.tool_calls == [ToolCall("fc-1", "list_tasks", {})]
    assert (first.input_tokens, first.output_tokens) == (50, 15)  # thinking counts as output
    chat.add_tool_results([ToolResult(first.tool_calls[0], "8 open tasks", is_error=False)])
    second = await chat.step()
    assert second.text == "You have 8 tasks." and second.tool_calls == []

    sent = models.requests[1]
    assert [content.role for content in sent] == ["user", "model", "user"]
    assert sent[1].parts is not None and sent[1].parts[0].thought_signature == SIGNATURE
    returned = sent[2].parts[0].function_response if sent[2].parts else None
    assert returned is not None and returned.id == "fc-1"
    assert returned.response == {"result": "8 open tasks"}


async def test_thoughts_are_not_shown_to_the_owner() -> None:
    llm, _ = gemini(
        [response(types.Part(text="planning...", thought=True), types.Part(text="Hello!"))]
    )
    chat = llm.start(model="m", system="s", history=[], message="hi", tools=[])
    assert (await chat.step()).text == "Hello!"


async def test_timeouts_and_server_errors_are_retried_twice() -> None:
    unavailable = errors.ServerError(503, {"error": {"status": "UNAVAILABLE", "message": "busy"}})
    llm, _ = gemini([unavailable, unavailable, response(types.Part(text="ok"))])
    chat = llm.start(model="m", system="s", history=[], message="hi", tools=[])
    reply = await chat.step()
    assert reply.text == "ok" and reply.attempts == 3


async def test_gives_up_after_three_attempts() -> None:
    unavailable = errors.ServerError(503, {"error": {"status": "UNAVAILABLE", "message": "busy"}})
    llm, _ = gemini([unavailable] * 3)
    chat = llm.start(model="m", system="s", history=[], message="hi", tools=[])
    with pytest.raises(LLMError) as error:
        await chat.step()
    assert error.value.kind == "unavailable" and error.value.attempts == 3


async def test_daily_quota_is_not_retried() -> None:
    quota = errors.ClientError(
        429,
        {
            "error": {
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota exceeded for metric: GenerateRequestsPerDayPerProjectPerModel",
            }
        },
    )
    llm, models = gemini([quota, response(types.Part(text="never"))])
    chat = llm.start(model="m", system="s", history=[], message="hi", tools=[])
    with pytest.raises(LLMError) as error:
        await chat.step()
    assert error.value.kind == "daily_quota" and len(models.requests) == 1


def test_error_classification() -> None:
    def kind(code: int, status: str, message: str = "") -> str:
        body = {"error": {"status": status, "message": message}}
        error = errors.ClientError(code, body) if code < 500 else errors.ServerError(code, body)
        return classify(error).kind

    assert kind(429, "RESOURCE_EXHAUSTED", "per minute") == "rate_limited"
    assert kind(400, "INVALID_ARGUMENT") == "refused"
    assert kind(403, "PERMISSION_DENIED") == "setup"
    assert kind(500, "INTERNAL") == "unavailable"


async def test_no_answer_at_all_is_refused() -> None:
    blocked = types.GenerateContentResponse(candidates=[])
    llm, _ = gemini([blocked])
    chat = llm.start(model="m", system="s", history=[], message="hi", tools=[])
    with pytest.raises(LLMError) as error:
        await chat.step()
    assert error.value.kind == "refused"
