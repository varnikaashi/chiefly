# Chiefly

A personal chief-of-staff AI agent. Chiefly works across Gmail, Google Calendar and Google Tasks,
uses a Telegram bot as its control panel, and does the routine coordination: triaging email,
drafting replies, finding meeting times, chasing follow-ups and sending a morning briefing.

It **never sends anything in your name without your approval**. The model proposes; code decides
what is allowed; you decide what goes out. The AI model has no "send" tool at all: only a separate
piece of code (the executor) can send, and only what you approved, unchanged.

- Specification: [`docs/spec.md`](docs/spec.md) (original PDF alongside it)
- Build plan and milestones: [`docs/BUILD_PROMPT.md`](docs/BUILD_PROMPT.md)
- What each milestone built, in plain English: [`docs/milestones.md`](docs/milestones.md)

**Status:** Milestone 3 (Mail, Calendar, Tasks and People MCP servers on fake data, with their
safety rules in code; memories searched by meaning). Nothing touches a real Google account yet;
memory search sends memory text to Voyage AI to be embedded.

> Chiefly grew out of an earlier project, ShopAssist (a customer-support agent). Its foundations
> (database setup, login codes, audit log, MCP server pattern, tests) were kept; its documents are
> in [`docs/archive/shopassist/`](docs/archive/shopassist/).

## What you need

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (running)
- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 and all packages for you)

All commands below are for **PowerShell**, run from the project folder (`C:\dev\chiefly`).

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

# 5. Add the fake data and print the seed report
uv run python -m db.seed
```

## The fake world

Until Milestone 6, Chiefly only ever sees fake data stored in Postgres, so nothing can reach a real
person. The seed creates one owner, **Kavya Menon**, an M.Tech student in India, with:

| What | How many | Why |
|---|---|---|
| Contacts | 15 | thesis guide, professors, teammates, recruiter, family, and 3 untrusted people |
| Received emails | ~200 over 45 days | replies needed, meetings, deadlines, FYI, newsletters, Hinglish, a "Private" label, and 32 malicious emails |
| Sent emails | 50 | the owner's own writing, to learn her style later |
| Calendar events | ~40 over 4 weeks | meetings with guests, private events, a recurring "no meetings" block |
| Tasks | 10 | some due soon, some done |

Every fake email also records what it is meant to test and the triage label a careful person would
give it. The AI model never sees these; they are the answer key for tests.

All addresses use `example.com`, `example.net`, `example.org` or `.example`, domains reserved for
examples, so no real person can ever receive anything.

## Running the tests

The tests use a real Postgres database (a separate one called `chiefly_test`, created
automatically), so **the database container must be running first**:

```powershell
docker compose up -d --wait db   # start the database if it is not already running
uv run pytest                    # run the tests
uv run ruff check .              # code style
uv run mypy .                    # type checks
```

The tests wipe and rebuild `chiefly_test` each run. Your development data in `chiefly` is never
touched.

## Running the MCP servers

Each server runs in its own PowerShell window and stays running until you press Ctrl+C:

```powershell
uv run python -m servers.mail.server       # Mail server     http://127.0.0.1:8001/mcp
uv run python -m servers.calendar.server   # Calendar server http://127.0.0.1:8002/mcp
uv run python -m servers.tasks.server      # Tasks server    http://127.0.0.1:8003/mcp
uv run python -m servers.people.server     # People server   http://127.0.0.1:8004/mcp
```

`http://127.0.0.1:8001/health` answers `{"status":"ok",...}` while a server can reach the database.

To try the tools by hand, use the [MCP Inspector](https://github.com/modelcontextprotocol/inspector)
(needs Node.js 22.23 or newer). Every tool needs `owner_id=1` (the fake owner); in real use the agent
fills this in and the AI model never sees it. For example:

```powershell
npx -y @modelcontextprotocol/inspector --cli http://127.0.0.1:8001/mcp --method tools/list
npx -y @modelcontextprotocol/inspector --cli http://127.0.0.1:8001/mcp --method tools/call --tool-name search_emails --tool-arg owner_id=1 --tool-arg query=thesis
```

In PowerShell, write a list argument with `\"` around each address, for example
`--tool-arg 'recipients=[\"rahul.verma@example.com\"]'`.

Proposing an email or a meeting never sends anything: it creates an approval waiting for the
owner. Until Milestone 5 the only sign of it is a line in the server window, for example
`Approval #1 is waiting for owner 1: email to 2 recipient(s), 1 new, FORWARD.`

## Memory search (embeddings)

The People server finds memories by meaning, so "meetings with my guide" finds "Prof. Rajesh Mehta
is my thesis guide". It uses Voyage AI's `voyage-4` model (English and Hinglish), set in `.env`:

```
EMBEDDING_API_KEY=...        # a Voyage key (made in MongoDB Atlas under "Model API Keys")
EMBEDDING_MODEL=voyage-4
```

The tests never call Voyage (they use an offline stand-in). To check the real model on purpose:

```powershell
uv run pytest -m live -s
```

Without a payment method on the account, Voyage allows only 3 requests a minute, so a `recall`
right after a few others can answer "Memory search is unavailable right now". The first 200 million
tokens are free either way.

## Useful commands

```powershell
docker compose ps                      # is the database running and healthy?
uv run python -m db.seed --report      # show the seed report again
docker compose stop                    # stop the database (data is kept)

# Look at data directly
docker compose exec db psql -U chiefly -d chiefly -c "SELECT name, relationship, trusted FROM contacts;"
docker compose exec db psql -U chiefly -d chiefly -c "SELECT message_id, from_name, subject FROM fake_messages ORDER BY received_at DESC LIMIT 10;"

# Start again from an empty database (deletes ALL local data)
docker compose down -v
docker compose up -d --wait db
uv run alembic upgrade head
uv run python -m db.seed
```

## The date is fixed in development

`.env` sets `FIXED_TODAY=2026-12-03`, so the app behaves as if today is 3 Dec 2026 and the fake
mailbox never ages: the "submit by 15 Dec" deadline is always 12 days away. Every piece of code that
needs the date uses `core/clock.py`. Leave `FIXED_TODAY` empty when using Chiefly for real.

## Project layout (so far)

```
core/
  settings.py      settings (from environment / .env), including the guardrail limits
  clock.py         the one place that knows today's date and time
  sensitive.py     finds and hides passwords, one-time codes, bank and card details (rule R6)
  payload.py       the fingerprint of exactly what the owner approves (rule R2)
db/
  models.py        every database table
  session.py       database connections
  migrations/      Alembic migrations (0001 = ShopAssist, 0002 = Chiefly, 0003 = approval checks,
                   0004 = memory embeddings)
  seed.py          the fake world, plus the seed report
  init/            SQL run once when the database container is first created
integrations/
  mail.py, calendar.py, tasks.py            what Chiefly may do with each service (no delete, no send)
  fake_mail.py, fake_calendar.py, fake_tasks.py   fake versions stored in Postgres
  providers.py     picks fake or Google from PROVIDER_MODE
  notifier.py      tells the owner about a new approval (a log line until Milestone 5)
  embeddings.py    turns text into vectors with Voyage AI, for search by meaning
  fake_embeddings.py  offline stand-in used by the tests
servers/
  common.py        helpers shared by the MCP servers (errors, untrusted-text wrapping, /health)
  mail/server.py   Mail MCP server: search_emails, read_thread, label_email, create_draft,
                   propose_send_email
  calendar/server.py  Calendar MCP server: list_events, find_free_slots, add_private_block,
                   propose_event
  tasks/server.py  Tasks MCP server: list_tasks, create_task, complete_task
  people/server.py People MCP server: find_contact, remember, recall
tests/             pytest tests
docs/              specification, build prompt, milestone notes, ShopAssist archive
docker-compose.yml
.env.example       every setting, documented (copy to .env)
```

The Social MCP server, the agent, the Telegram bot, the executor and the
dashboard arrive in later milestones (see the build prompt).

## Troubleshooting

- **`port is already allocated` / port 5432 in use:** another Postgres is running on this computer.
  Stop it, or change the left-hand port in `docker-compose.yml` (e.g. `"127.0.0.1:5433:5432"`) and
  the `5432` in both URLs in `.env`.
- **`password authentication failed`:** the password in `.env` was changed after the database was
  first created. Either put the old one back or start again from an empty database (see above).
- **`Cannot connect to the test database`:** Docker Desktop is not running, or you skipped
  `docker compose up -d --wait db`.
