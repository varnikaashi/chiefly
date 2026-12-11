"""Helpers for testing an MCP server through a real in-process MCP client.

Calls go through the same argument validation and error handling as a real
call from the agent, so the tests see exactly what the model would see.
"""

from dataclasses import dataclass, field
from typing import Any

import httpx
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, InputRequiredResult, Tool
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from integrations.notifier import ApprovalNotice
from servers.common import result_text


class RecordingNotifier:
    """A notifier that remembers what it was told, so tests can count notices."""

    def __init__(self) -> None:
        self.notices: list[ApprovalNotice] = []

    async def approval_created(self, notice: ApprovalNotice) -> None:
        self.notices.append(notice)


def bound_sessions(connection: Any) -> async_sessionmaker[AsyncSession]:
    """Sessions inside the test's transaction, so everything is rolled back afterwards."""
    return async_sessionmaker(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )


@dataclass
class Caller:
    """Calls one server's tools as a given owner."""

    server: MCPServer
    db: AsyncSession
    owner: int
    notifier: RecordingNotifier = field(default_factory=RecordingNotifier)

    async def call(self, tool: str, args: dict[str, Any]) -> CallToolResult:
        # A fresh client per call (anyio clients can't live inside a pytest fixture).
        async with Client(self.server) as client:
            return await client.call_tool(tool, args)

    async def list_tools(self) -> list[Tool]:
        async with Client(self.server) as client:
            return (await client.list_tools()).tools

    async def ok(self, tool: str, **args: Any) -> dict[str, Any]:
        """Call a tool that should succeed; return its structured result.

        Pass owner=... to call as a different owner (default: the seeded owner).
        """
        owner = args.pop("owner", None) or self.owner
        result = await self.call(tool, {"owner_id": owner, **args})
        assert not result.is_error, result_text(result)
        assert result.structured_content is not None
        return dict(result.structured_content)

    async def error(self, tool: str, **args: Any) -> str:
        """Call a tool that should fail; return the error message the model would read."""
        owner = args.pop("owner", None) or self.owner
        result = await self.call(tool, {"owner_id": owner, **args})
        assert result.is_error, f"expected an error, got: {result_text(result)}"
        # The SDK puts "Error executing tool <name>: " in front of our sentence.
        return result_text(result).removeprefix(f"Error executing tool {tool}: ")

    async def count(self, model: type, **where: Any) -> int:
        query = select(func.count()).select_from(model)
        for column, value in where.items():
            query = query.where(getattr(model, column) == value)
        return await self.db.scalar(query) or 0


def structured(result: CallToolResult | InputRequiredResult) -> dict[str, Any]:
    """The structured content of a successful direct server.call_tool(...)."""
    assert isinstance(result, CallToolResult)
    assert not result.is_error, result_text(result)
    assert result.structured_content is not None
    return dict(result.structured_content)


async def get_health(server: MCPServer) -> httpx.Response:
    app = server.streamable_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        return await http.get("/health")
