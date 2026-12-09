# ShopAssist

A customer-support AI agent for an online store in India. It answers order questions and can
cancel orders, change addresses, issue refunds and hand over to a human, safely, in English, Hindi
or Hinglish. The model decides what to *try*; code decides what is *allowed*.

- Specification: [`docs/spec.md`](docs/spec.md) (original PDF alongside it)
- Build plan and milestones: [`docs/BUILD_PROMPT.md`](docs/BUILD_PROMPT.md)

**Status:** Milestone 2 (Orders MCP server with every refund, cancel and address rule enforced in code).

## What you need

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (running)
- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 and all packages for you)
- [Node.js](https://nodejs.org/) (only for the MCP Inspector, to call tools by hand)

All commands below are for **PowerShell**, run from the project folder (`C:\dev\shopassist`).

## First-time setup

```powershell
# 1. Install Python packages
uv sync

# 2. Create your settings file (only once). Optionally edit .env and choose your own
#    database password: change it in all three places (POSTGRES_PASSWORD, DATABASE_URL,
#    TEST_DATABASE_URL) BEFORE step 3.
Copy-Item .env.example .env

# 3. Start the database (Postgres 16 with pgvector) in the background
docker compose up -d --wait db

# 4. Create the tables
uv run alembic upgrade head

# 5. Add the demo data (20 customers, 2 staff, 100 orders) and print a coverage report
uv run python -m db.seed
```

The seed prints a password for the two staff accounts once. It is only needed from Milestone 6,
and you can fix it in advance by setting `SEED_STAFF_PASSWORD` in `.env` before seeding.

## Running the tests

The tests use a real Postgres database (a separate one called `shopassist_test`, created
automatically), so **the database container must be running first**:

```powershell
docker compose up -d --wait db   # start the database if it is not already running
uv run pytest                    # run the tests
uv run ruff check .              # code style
uv run mypy .                    # type checks
```

The tests wipe and rebuild `shopassist_test` each run. Your development data in `shopassist` is
never touched.

## The Orders MCP server

The Orders server is the only part of ShopAssist that changes orders and refunds. It checks every
rule in code (Section 10 of the build prompt), whatever the AI model asks for.

```powershell
uv run python -m servers.orders.server    # runs until you press Ctrl+C
```

It listens on `http://127.0.0.1:8001/mcp`; `http://127.0.0.1:8001/health` says whether it can
reach the database. To call a tool by hand, open a **second** PowerShell window and use the MCP
Inspector, for example:

```powershell
npx -y @modelcontextprotocol/inspector --cli http://127.0.0.1:8001/mcp --transport http --method tools/call --tool-name lookup_order --tool-arg customer_id=1 --tool-arg order_id=ORD-1001
```

Or run `npx -y @modelcontextprotocol/inspector` for the point-and-click version in your browser
(choose transport "Streamable HTTP" and URL `http://127.0.0.1:8001/mcp`).

`customer_id` is a hidden input: in the real app the agent fills it in from the login session, and
the AI model never sees it. When you call tools by hand you play the agent, so you type it yourself.
In freshly seeded data, customer 1 is Priya Sharma (owner of ORD-1001 to ORD-1014) and customer 2 is
Rahul Verma (owner of ORD-1006).

When a tool refuses (for example a refund after 31 days), the Inspector also prints a red
`NativeCommandError` block in PowerShell. That is expected: it is how the Inspector reports
"the tool said no". The tool's own message is the `"text"` just above it.

## Useful commands

```powershell
docker compose ps                      # is the database running and healthy?
uv run python -m db.seed --report      # show which rule cases the seed data covers
docker compose stop                    # stop the database (data is kept)

# Look at data directly
docker compose exec db psql -U shopassist -d shopassist -c "SELECT id, status, total_inr FROM orders ORDER BY id LIMIT 20;"

# Start again from an empty database (deletes ALL local data)
docker compose down -v
docker compose up -d --wait db
uv run alembic upgrade head
uv run python -m db.seed
```

## The date is fixed in development

`.env` sets `FIXED_TODAY=2026-12-03`, so the app behaves as if today is 3 Dec 2026. Seeded order
ages never drift: ORD-1009 is always delivered exactly 30 days ago. Every piece of code that needs
the date uses `core/clock.py`. Leave `FIXED_TODAY` empty in the deployed demo.

## Project layout (so far)

```
core/            settings (from environment / .env) and the clock
servers/
  common.py      helpers shared by the MCP servers (errors, formatting, /health, running)
  orders/server.py  the Orders MCP server: lookup_order, cancel_order, update_address, issue_refund
db/
  models.py      the 12 database tables
  session.py     database connections
  migrations/    Alembic migrations (the real table definitions)
  seed.py        demo data covering every business rule
  init/          SQL run once when the database container is first created
tests/           pytest tests
docs/            specification and build prompt
docker-compose.yml
.env.example     every setting, documented (copy to .env)
```

## Troubleshooting

- **`port is already allocated` / port 5432 in use:** another Postgres is running on this computer.
  Stop it, or change the left-hand port in `docker-compose.yml` (e.g. `"127.0.0.1:5433:5432"`) and
  the `5432` in both URLs in `.env`.
- **`password authentication failed`:** the password in `.env` was changed after the database was
  first created. Either put the old one back or start again from an empty database (see above).
- **`Cannot connect to the test database`:** Docker Desktop is not running, or you skipped
  `docker compose up -d --wait db`.
