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

**Status:** Milestone 1 (project repurposed from ShopAssist; Chiefly tables; fake mailbox,
calendar and tasks with seed data). Nothing touches a real account yet.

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
core/              settings (from environment / .env) and the clock
db/
  models.py        every database table
  session.py       database connections
  migrations/      Alembic migrations (0001 = ShopAssist, 0002 = Chiefly)
  seed.py          the fake world, plus the seed report
  init/            SQL run once when the database container is first created
integrations/
  mail.py, calendar.py, tasks.py            what Chiefly may do with each service (no delete, no send)
  fake_mail.py, fake_calendar.py, fake_tasks.py   fake versions stored in Postgres
  providers.py     picks fake or Google from PROVIDER_MODE
servers/
  common.py        helpers shared by the MCP servers (errors, untrusted-text wrapping, /health)
tests/             pytest tests
docs/              specification, build prompt, milestone notes, ShopAssist archive
docker-compose.yml
.env.example       every setting, documented (copy to .env)
```

The Mail, Calendar, Tasks, People and Social MCP servers, the agent, the Telegram bot, the executor
and the dashboard arrive in later milestones (see the build prompt).

## Troubleshooting

- **`port is already allocated` / port 5432 in use:** another Postgres is running on this computer.
  Stop it, or change the left-hand port in `docker-compose.yml` (e.g. `"127.0.0.1:5433:5432"`) and
  the `5432` in both URLs in `.env`.
- **`password authentication failed`:** the password in `.env` was changed after the database was
  first created. Either put the old one back or start again from an empty database (see above).
- **`Cannot connect to the test database`:** Docker Desktop is not running, or you skipped
  `docker compose up -d --wait db`.
