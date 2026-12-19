"""Pieces shared by all five Chiefly MCP servers (Mail, Calendar, Tasks, People, Social).

- `ChieflyMCP`: the SDK's MCPServer, but invalid arguments come back as short
  sentences the model can act on, instead of a technical validation dump.
- `OwnerId`: the hidden input every tool takes. The agent fills it in from the
  linked Telegram chat or dashboard session; the model never sees or chooses it.
- `EmailAddress`, `ThreadId`, `MessageId`: inputs checked before a tool runs.
- `get_owner`, `lock_owner`, `audit`: the database steps every server repeats.
- `india_time` and friends: times read and written in India time.
- `wrap_untrusted`: marks outside text (email bodies, event descriptions, links)
  as data, so the model is never tempted to follow instructions hidden in it.
- `inr()` and `indian_date()`: amounts and dates written the Indian way.
- `add_health_route` and `serve`: the /health endpoint and the HTTP runner.

Kept from ShopAssist, where this pattern was first built for the Orders server.
"""

import re
from datetime import datetime, time, timedelta
from typing import Annotated, Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult
from pydantic import Field, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.responses import JSONResponse

from core import clock
from db.models import AuditLog, Owner
from db.session import run
from integrations.errors import ProviderError

# --- Inputs ---------------------------------------------------------------------

# Hidden inputs: the agent removes these from the schema the model sees and fills
# them in from the linked chat or dashboard session. The model can never choose them.
HIDDEN_ARGUMENTS = ("owner_id",)

OwnerId = Annotated[
    int, Field(gt=0, description="Hidden: added by the agent from the linked chat or session.")
]

# A deliberately simple address check: something@domain.tld, no spaces or brackets.
EMAIL_PATTERN = r"^[^@\s<>(),;:\"]+@[^@\s<>(),;:\"]+\.[A-Za-z]{2,}$"
EmailAddress = Annotated[
    str, Field(pattern=EMAIL_PATTERN, max_length=254, description="An email address.")
]

# Mailbox IDs (FakeMail's "thr-0001" or Gmail's hex IDs): letters, digits, - _ . only.
_ID_PATTERN = r"^[A-Za-z0-9_.-]+$"
ThreadId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=100,
        pattern=_ID_PATTERN,
        description="A thread ID from search_emails.",
    ),
]
MessageId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=100,
        pattern=_ID_PATTERN,
        description="A message ID from search_emails or read_thread.",
    ),
]

# Clear sentences for invalid arguments, by argument name. Each server adds its own
# (see ChieflyMCP's argument_help).
_ARGUMENT_HELP: dict[str, str] = {
    "owner_id": "owner_id is missing or invalid. It is filled in by the agent, not the model.",
    "thread_id": "thread_id must be a thread ID exactly as search_emails returned it.",
    "message_id": "message_id must be a message ID exactly as search_emails or read_thread "
    "returned it.",
}


def _explain(error: ValidationError, help_by_name: dict[str, str]) -> str:
    """Turn a pydantic validation error into short sentences, without echoing the input."""
    sentences = []
    for problem in error.errors():
        field = ".".join(str(part) for part in problem["loc"])
        name = str(problem["loc"][0]) if problem["loc"] else field  # "recipients.2" -> recipients
        if problem["type"] == "missing":
            sentences.append(f"{field} is required.")
        else:
            sentences.append(help_by_name.get(name, f"{field}: {problem['msg']}."))
    return "Invalid arguments. " + " ".join(dict.fromkeys(sentences))


class ChieflyMCP(MCPServer):
    """MCPServer with model-friendly messages for invalid arguments.

    `argument_help` adds this server's own sentences, by argument name, e.g.
    {"days_back": "days_back must be between 1 and 30."}.
    """

    def __init__(
        self, *args: Any, argument_help: dict[str, str] | None = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._argument_help = {**_ARGUMENT_HELP, **(argument_help or {})}

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as error:
            if isinstance(error.__cause__, ValidationError):
                raise ToolError(_explain(error.__cause__, self._argument_help)) from None
            if isinstance(error.__cause__, ProviderError):
                # Google not connected, a permission missing, Google busy...: its sentence.
                raise ToolError(str(error.__cause__)) from None
            raise


def result_text(result: CallToolResult) -> str:
    """All text in a tool result (handy in tests and scripts)."""
    return "\n".join(part.text for part in result.content if part.type == "text")


# --- Database steps shared by the servers ---------------------------------------


async def get_owner(session: AsyncSession, owner_id: int) -> Owner:
    """The owner, or an error. Only a bug in the agent can send an unknown owner_id."""
    owner = await session.get(Owner, owner_id)
    if owner is None:
        raise ToolError("Internal error: unknown owner. This is a bug in the agent, not the model.")
    return owner


# A fixed number naming "Chiefly server writes" among Postgres advisory locks.
_LOCK_NAMESPACE = 7_301


async def lock_owner(session: AsyncSession, owner_id: int) -> None:
    """Make this owner's changes run one at a time until the transaction ends.

    Used where a retry must not create a duplicate (two identical calls arriving
    together): the second waits, then finds what the first one made. It is an
    advisory lock, so it blocks no reads and no other owner.
    """
    await session.execute(select(func.pg_advisory_xact_lock(_LOCK_NAMESPACE, owner_id)))


def audit(owner_id: int, action: str, target: str | None, **details: object) -> AuditLog:
    """An audit log entry for a change the agent made (saved in the caller's transaction)."""
    return AuditLog(
        owner_id=owner_id,
        actor="agent",
        action=action,
        target=target,
        details=details,
        created_at=clock.now(),
    )


def normalise_addresses(addresses: list[str]) -> list[str]:
    """Lowercase, trimmed and without repeats, keeping the order given."""
    return list(dict.fromkeys(address.strip().lower() for address in addresses))


# --- Times (the owner lives in India) ----------------------------------------------


def india_time(moment: datetime) -> datetime:
    """A time from the model: without a time zone it means India time."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=clock.IST)
    return moment.astimezone(clock.IST)


def iso_india(moment: datetime) -> str:
    """'2026-12-10T15:00:00+05:30': exact, and easy for the model to copy back."""
    return moment.astimezone(clock.IST).isoformat()


def clock_time(moment: datetime | time) -> str:
    """'3 pm', '10:30 am'."""
    hour = moment.hour % 12 or 12
    minutes = "" if moment.minute == 0 else f":{moment.minute:02d}"
    return f"{hour}{minutes} {'am' if moment.hour < 12 else 'pm'}"


def readable_time(moment: datetime) -> str:
    """'Thu 10 Dec 2026, 3 pm' in India time."""
    local = moment.astimezone(clock.IST)
    return f"{local:%a} {indian_date(local)}, {clock_time(local)}"


def round_up(moment: datetime, minutes: int) -> datetime:
    """The next time on a `minutes` boundary (10:50 -> 11:00 for 15 minutes)."""
    step = timedelta(minutes=minutes)
    floor = moment.replace(second=0, microsecond=0)
    floor -= timedelta(minutes=floor.minute % minutes)
    return floor if floor == moment else floor + step


def one_line(text: str, limit: int) -> str:
    """Collapse spaces and line breaks and cut to `limit` characters (for snippets)."""
    flat = re.sub(r"\s+", " ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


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
