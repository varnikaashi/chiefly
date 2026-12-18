"""Run the four MCP servers (Mail, Calendar, Tasks, People) in one window, for development.

    uv run python -m servers.all

Each still listens on its own port (8001 to 8004), exactly as if started on its
own. Ctrl+C stops all four. From Milestone 12 each runs in its own container.
"""

import asyncio
import contextlib
import logging

import uvicorn

from core.settings import get_settings
from db.session import run
from servers.calendar.server import build_server as calendar_server
from servers.common import ChieflyMCP
from servers.mail.server import build_server as mail_server
from servers.people.server import build_server as people_server
from servers.tasks.server import build_server as tasks_server


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    settings = get_settings()
    servers: list[tuple[ChieflyMCP, int]] = [
        (mail_server(), settings.mail_mcp_port),
        (calendar_server(), settings.calendar_mcp_port),
        (tasks_server(), settings.tasks_mcp_port),
        (people_server(), settings.people_mcp_port),
    ]
    running = []
    for server, port in servers:
        app = server.streamable_http_app(host=settings.mcp_host)
        config = uvicorn.Config(app, host=settings.mcp_host, port=port, log_level="warning")
        running.append(uvicorn.Server(config).serve())
        print(f"{server.name}: http://{settings.mcp_host}:{port}/mcp")
    await asyncio.gather(*running)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        run(main())
