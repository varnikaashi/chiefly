"""ScriptedLLM: a pretend AI model that plays back prepared replies, for tests and AgentCI.

Each step of the script is either a ModelReply, an LLMError to raise, or a
function that builds the reply from the tool results the agent sent back (to
check what the model "saw"). Everything the agent passes in is recorded.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent.llm import HistoryTurn, LLMError, ModelReply, ToolCall, ToolResult, ToolSpec

Step = ModelReply | LLMError | Callable[[list[ToolResult]], ModelReply]


def says(text: str, tokens: int = 100) -> ModelReply:
    """A final answer in words."""
    return ModelReply(text, [], "scripted", tokens, tokens // 2, 0.01)


def calls(*tool_calls: tuple[str, dict[str, Any]], tokens: int = 100) -> ModelReply:
    """A step that asks for tools: calls(("search_emails", {"query": "thesis"}))."""
    return ModelReply(
        "",
        [ToolCall(f"call-{i}", name, args) for i, (name, args) in enumerate(tool_calls)],
        "scripted",
        tokens,
        tokens // 2,
        0.01,
    )


@dataclass
class Started:
    model: str
    system: str
    history: list[HistoryTurn]
    message: str
    tools: list[ToolSpec]
    tool_results: list[list[ToolResult]] = field(default_factory=list)


class ScriptedSession:
    def __init__(self, model: str, script: list[Step], record: Started) -> None:
        self.model = model
        self._script = script
        self._record = record

    async def step(self) -> ModelReply:
        if not self._script:
            raise AssertionError("the agent called the model more often than scripted")
        step = self._script.pop(0)
        if isinstance(step, LLMError):
            raise step
        if isinstance(step, ModelReply):
            return step
        last = self._record.tool_results[-1] if self._record.tool_results else []
        return step(last)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        self._record.tool_results.append(results)


class ScriptedLLM:
    def __init__(self, *scripts: Sequence[Step]) -> None:
        self._scripts = [list(script) for script in scripts]  # one per owner message
        self.started: list[Started] = []

    def start(
        self,
        *,
        model: str,
        system: str,
        history: list[HistoryTurn],
        message: str,
        tools: list[ToolSpec],
    ) -> ScriptedSession:
        record = Started(model, system, history, message, tools)
        self.started.append(record)
        script = self._scripts.pop(0) if self._scripts else []
        return ScriptedSession(model, script, record)
