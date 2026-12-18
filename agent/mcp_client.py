"""The agent's connection to the MCP servers (Mail, Calendar, Tasks, People).

- Lists every server's tools and gives the model a copy WITHOUT the hidden
  arguments (owner_id): the model can neither see nor choose them.
- Checks the model's arguments before calling (known tool, an object, required
  arguments present, no hidden or unknown arguments), then adds owner_id from
  the linked chat and calls the right server. The server checks everything
  again in detail and answers with plain sentences.
- Tool results are cut to a maximum length before the model reads them.

A server is given as a URL (http://127.0.0.1:8001/mcp) or, in tests, as the
server object itself, which runs in-process with exactly the same checks.
"""

import copy
import json
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.types import Tool

from agent.llm import ToolCall, ToolResult, ToolSpec
from servers.common import HIDDEN_ARGUMENTS, result_text

logger = logging.getLogger("chiefly.tools")

ServerTarget = str | MCPServer


@dataclass(frozen=True)
class KnownTool:
    server: str
    tool: Tool
    spec: ToolSpec  # what the model sees
    read_only: bool


def model_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The tool's input schema with the hidden arguments taken out."""
    visible = copy.deepcopy(schema)
    for name in HIDDEN_ARGUMENTS:
        visible.get("properties", {}).pop(name, None)
        if name in visible.get("required", []):
            visible["required"] = [item for item in visible["required"] if item != name]
    if not visible.get("required"):
        visible.pop("required", None)
    return visible


class Toolbox:
    """All the tools of all the servers. Open it once per owner message (`async with`)."""

    def __init__(self, servers: dict[str, ServerTarget], max_result_chars: int) -> None:
        self._targets = servers
        self._max_chars = max_result_chars
        self._clients: dict[str, Client] = {}
        self._tools: dict[str, KnownTool] = {}
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> "Toolbox":
        for name, target in self._targets.items():
            try:
                client = await self._stack.enter_async_context(Client(target))
                tools = (await client.list_tools()).tools
            except Exception:
                # One server down shouldn't stop the others; the model simply won't
                # have its tools this time.
                logger.warning("MCP server %s is unreachable; its tools are skipped.", name)
                continue
            self._clients[name] = client
            for tool in tools:
                read_only = bool(tool.annotations and tool.annotations.read_only_hint)
                spec = ToolSpec(tool.name, tool.description or "", model_schema(tool.input_schema))
                self._tools[tool.name] = KnownTool(name, tool, spec, read_only)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._stack.aclose()

    @property
    def unreachable(self) -> list[str]:
        return [name for name in self._targets if name not in self._clients]

    def specs(self) -> list[ToolSpec]:
        return [known.spec for known in self._tools.values()]

    def is_read_only(self, name: str) -> bool:
        known = self._tools.get(name)
        return known is not None and known.read_only

    def check(self, call: ToolCall) -> str | None:
        """Why this call can't be made, as a sentence for the model; None if it can."""
        known = self._tools.get(call.name)
        if known is None:
            return f"There is no tool called {call.name!r}. Use only the tools you were given."
        schema = known.spec.parameters
        properties = schema.get("properties", {})
        hidden = [name for name in call.args if name in HIDDEN_ARGUMENTS]
        if hidden:
            return f"Do not pass {', '.join(hidden)}: it is filled in automatically."
        unknown = [name for name in call.args if name not in properties]
        if unknown:
            return f"{call.name} has no argument(s) {', '.join(unknown)}."
        missing = [name for name in schema.get("required", []) if name not in call.args]
        if missing:
            return f"{call.name} needs {', '.join(missing)}."
        return None

    async def call(self, call: ToolCall, owner_id: int) -> ToolResult:
        problem = self.check(call)
        if problem is not None:
            return ToolResult(call, problem, is_error=True)
        known = self._tools[call.name]
        try:
            result = await self._clients[known.server].call_tool(
                call.name, {**call.args, "owner_id": owner_id}
            )
        except Exception:
            logger.exception("Tool %s failed on server %s.", call.name, known.server)
            return ToolResult(
                call,
                f"The {known.server} server could not be reached. Tell the owner to try again "
                "in a minute.",
                is_error=True,
            )
        text = result_text(result)
        prefix = f"Error executing tool {call.name}: "
        text = compact(text.removeprefix(prefix))
        if len(text) > self._max_chars:
            text = text[: self._max_chars] + "\n[cut: the result was too long; narrow the request]"
        return ToolResult(call, text, is_error=bool(result.is_error))


def compact(text: str) -> str:
    """JSON without indentation: the same content in fewer tokens (free limits count tokens)."""
    try:
        return json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
    except ValueError:
        return text  # a plain sentence


def server_urls() -> dict[str, ServerTarget]:
    """Where the four servers listen (from settings)."""
    from core.settings import get_settings

    settings = get_settings()
    host = settings.mcp_host
    return {
        "mail": f"http://{host}:{settings.mail_mcp_port}/mcp",
        "calendar": f"http://{host}:{settings.calendar_mcp_port}/mcp",
        "tasks": f"http://{host}:{settings.tasks_mcp_port}/mcp",
        "people": f"http://{host}:{settings.people_mcp_port}/mcp",
    }
