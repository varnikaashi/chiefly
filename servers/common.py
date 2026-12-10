"""Pieces shared by all five Chiefly MCP servers (Mail, Calendar, Tasks, People, Social).

- `ChieflyMCP`: the SDK's MCPServer, but invalid arguments come back as short
  sentences the model can act on, instead of a technical validation dump.
- `OwnerId`: the hidden input every tool takes. The agent fills it in from the
  linked Telegram chat or dashboard session; the model never sees or chooses it.
- `wrap_untrusted`: marks outside text (email bodies, event descriptions, links)
  as data, so the model is never tempted to follow instructions hidden in it.
- `inr()` and `indian_date()`: amounts and dates written the Indian way.
- `add_health_route` and `serve`: the /health endpoint and the HTTP runner.

Kept from ShopAssist, where this pattern was first built for the Orders server.
"""

from datetime import datetime
from typing import Annotated, Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult
from pydantic import Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.responses import JSONResponse

from core import clock
from db.session import run

# --- Inputs ---------------------------------------------------------------------

# Hidden inputs: the agent removes these from the schema the model sees and fills
# them in from the linked chat or dashboard session. The model can never choose them.
HIDDEN_ARGUMENTS = ("owner_id",)

OwnerId = Annotated[
    int, Field(gt=0, description="Hidden: added by the agent from the linked chat or session.")
]

# Clear sentences for invalid arguments, by argument name. The servers built in
# later milestones add their own entries here.
_ARGUMENT_HELP: dict[str, str] = {
    "owner_id": "owner_id is missing or invalid. It is filled in by the agent, not the model.",
}


def _explain(error: ValidationError) -> str:
    """Turn a pydantic validation error into short sentences, without echoing the input."""
    sentences = []
    for problem in error.errors():
        field = ".".join(str(part) for part in problem["loc"])
        if problem["type"] == "missing":
            sentences.append(f"{field} is required.")
        else:
            sentences.append(_ARGUMENT_HELP.get(field, f"{field}: {problem['msg']}."))
    return "Invalid arguments. " + " ".join(dict.fromkeys(sentences))


class ChieflyMCP(MCPServer):
    """MCPServer with model-friendly messages for invalid arguments."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as error:
            if isinstance(error.__cause__, ValidationError):
                raise ToolError(_explain(error.__cause__)) from None
            raise


def result_text(result: CallToolResult) -> str:
    """All text in a tool result (handy in tests and scripts)."""
    return "\n".join(part.text for part in result.content if part.type == "text")


# --- Output helpers -------------------------------------------------------------


def wrap_untrusted(source: str, content: str) -> str:
    """Put outside text (an email body, an event description, a link) inside data markers.

    Angle brackets are escaped so the text cannot close the marker early and
    smuggle "instructions" outside it.
    """
    safe = content.replace("<", "&lt;").replace(">", "&gt;")
    return f'<untrusted_data source="{source}">{safe}</untrusted_data>'


def inr(amount: int) -> str:
    """Rupees with Indian digit grouping: 2300 -> '₹2,300', 125000 -> '₹1,25,000'."""
    digits = str(abs(amount))
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups: list[str] = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        groups.insert(0, head)
        digits = ",".join(groups) + "," + tail
    return ("-" if amount < 0 else "") + "₹" + digits


def indian_date(moment: datetime | None) -> str | None:
    """'3 Dec 2026' (date in India), or None."""
    if moment is None:
        return None
    day = moment.astimezone(clock.IST)
    return f"{day.day} {day:%b %Y}"


# --- Running ----------------------------------------------------------------------


def add_health_route(server: MCPServer, sessions: async_sessionmaker[AsyncSession]) -> None:
    """GET /health: 200 if the server can reach the database, 503 if not."""

    @server.custom_route("/health", methods=["GET"])  # type: ignore[untyped-decorator]  # SDK decorator has no types
    async def health(request: Request) -> JSONResponse:
        try:
            async with sessions() as session:
                await session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503)
        return JSONResponse({"status": "ok", "server": server.name})


def serve(server: MCPServer, host: str, port: int) -> None:
    """Run an MCP server over Streamable HTTP at http://host:port/mcp (blocks until stopped)."""
    app = server.streamable_http_app(host=host)
    config = uvicorn.Config(app, host=host, port=port, log_level="info")
    # run() picks an event loop that works with psycopg on Windows too.
    run(uvicorn.Server(config).serve())
