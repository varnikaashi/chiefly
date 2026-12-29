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
- Where Chiefly differs from the spec or build plan, and why: [`docs/deviations.md`](docs/deviations.md)

**Status:** Milestone 5 (chat with Chiefly in Telegram about the fake mailbox, calendar, tasks and
contacts; anything it wants to send becomes an approval card with Approve, Edit and Reject; only
an approved, unchanged card is "sent", into the fake Sent folder or fake calendar; `/pause`
stops all sending). The AI model is Google Gemini on the free tier.
Nothing touches a real Google account yet. Messages are sent to Gemini, and memory text to Voyage AI.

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

Or all four in one window: `uv run python -m servers.all`.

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

## Talking to Chiefly in Telegram

Needs `LLM_API_KEY` (a free Gemini key) and `TELEGRAM_BOT_TOKEN` in `.env`. Use two PowerShell windows:

```powershell
uv run python -m servers.all    # window 1: the four MCP servers (ports 8001 to 8004)
uv run python -m bot.main       # window 2: the Telegram bot and the agent
```

The first time, link your Telegram chat (in a third window):

```powershell
uv run python -m bot.link
```

Open the printed `https://t.me/...?start=...` link and press **Start**. The link works once, for 10
minutes. From then on Chiefly answers only that chat; messages from anyone else get no reply and
are written to the audit log.

Models, the prompt version and the limits (8 model calls per message, 30-second timeout, and so on)
are in `configs/agent.yaml`. Every model call's tokens, cost and time are saved in the `llm_calls`
table:

```powershell
docker compose exec db psql -U chiefly -d chiefly -c "SELECT created_at, model, input_tokens, output_tokens, duration_ms, outcome FROM llm_calls ORDER BY id DESC LIMIT 10;"
```

### Approval cards

When Chiefly drafts an email or a meeting invite and proposes it, a card arrives in the chat: To
(new addresses marked 🔴 NEW RECIPIENT), FORWARD if the thread goes to someone new, the subject and
the full text, and why Chiefly drafted it. Its buttons:

- **Approve**: the executor checks that the content is exactly what you saw, that Chiefly isn't
  paused, the sending limits (20 emails a day, 5 an hour) and the sensitive-data scan, then sends
  it once (a second tap says "Already sent"). The card changes to "Sent at 10:42 am".
- **Edit**: the card closes and Chiefly asks what to change. Answer with Telegram's reply; a new
  draft comes as a new card. The old card can never be approved.
- **Reject**: nothing is sent. Reply to the question that follows if you'd like Chiefly to
  remember why.

A card not answered within 48 hours expires. Commands: `/pending` lists the waiting cards and
sends them again, `/pause` stops all sending at once, `/resume` starts again. Until Milestone 7,
"sending" means the fake Sent folder (`fake_sent`) and the fake calendar (`fake_events`):

```powershell
docker compose exec db psql -U chiefly -d chiefly -c "SELECT id, status, sent_at, error FROM approvals ORDER BY id DESC LIMIT 10;"
```

If Chiefly stops while sending, on start-up it checks the Sent folder (or the calendar) for that
approval's fixed message ID before doing anything, so nothing is ever sent twice.

## The dashboard, and connecting Google (Milestone 6)

The dashboard is a small website that only your own computer can open. It has the login,
**Connect Google**, **Disconnect** and **Link Telegram**. One-time setup of its two secrets
(the command writes them into `.env` without showing them):

```powershell
uv run python -m core.make_secrets
uv run alembic upgrade head
uv run python -m app.main      # then open http://localhost:8000 (use "localhost", not 127.0.0.1)
```

Log in with the owner's address (`kavya.menon@example.com` with the fake data). The 6-digit code
appears in the dashboard's window while Chiefly runs on your laptop.

### Google Cloud setup (once)

Use the Google account you want Chiefly to read (a separate test account is safest).

1. Open [console.cloud.google.com](https://console.cloud.google.com), create a project (for
   example "Chiefly"), and make sure it is selected at the top.
2. Turn on the three APIs: **Menu > APIs & Services > Library**. Search for **Gmail API** and
   click **Enable**. Do the same for **Google Calendar API** and **Google Tasks API**.
3. **Menu > Google Auth platform > Branding**, then **Get Started**:
   - App name `Chiefly`, and your email as the support email;
   - Audience **External**;
   - your email as the contact address;
   - tick the agreement, then **Create**.
4. **Google Auth platform > Audience**: under **Test users** click **Add users**, add the Gmail
   address Chiefly will read, then **Save**. The publishing status stays **Testing**.
5. *(Optional)* **Google Auth platform > Data Access > Add or remove scopes**. Chiefly asks for
   its scopes when you sign in, so you can skip this step. Listing them here just records them
   on the project. Under **Manually add scopes**, paste these three lines, click
   **Add to table**, then **Update** and **Save**:
   ```
   https://www.googleapis.com/auth/gmail.readonly
   https://www.googleapis.com/auth/calendar.events.readonly
   https://www.googleapis.com/auth/tasks.readonly
   ```
   Add only these three, all read-only (Gmail, Calendar events, Tasks).
6. **Google Auth platform > Clients > Create Client**:
   - Application type **Web application**, name `Chiefly dashboard`;
   - under **Authorized redirect URIs** click **Add URI** and enter exactly
     `http://localhost:8000/google/callback`;
   - **Create**.
7. Copy the **Client ID** and **Client secret** from the window that appears (copy the secret
   straight away). Put them in `.env`:
   ```
   GOOGLE_CLIENT_ID=paste-the-client-id
   GOOGLE_CLIENT_SECRET=paste-the-client-secret
   ```
8. Restart the dashboard. Click **Connect Google**, sign in, and tick every box. Google will
   warn that the app isn't verified: click **Continue**, as it is your own app.

Chiefly asks only to **read** (Gmail, Calendar events, Tasks). The refresh token is stored
encrypted with `TOKEN_ENCRYPTION_KEY`.

**The 7-day limit.** Because the project is in Testing, Google stops accepting the connection
7 days after you connect. The dashboard shows the date. Reconnecting takes two clicks.
**Disconnect** revokes the access with Google and deletes the token. You can also remove Chiefly
at [myaccount.google.com/permissions](https://myaccount.google.com/permissions).

### Reading your real account

```powershell
uv run python -m integrations.google_check   # counts only: emails, events, tasks; token encrypted?
```

To make Chiefly itself (Telegram and the MCP servers) use the real account, set
`PROVIDER_MODE=google` in `.env` and restart `servers.all` and `bot.main`. Set it back to `fake`
for the fake world. With `google`, `FIXED_TODAY` is ignored, because real email has real dates.
Until Milestone 7 Chiefly can only read. Labelling, drafts, private blocks, new tasks and sending
are refused with a clear sentence.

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

Without a payment method on the account, Voyage allows only 3 requests a minute. Chiefly never
sends more: your preferences are given to the model directly (no search), `recall` is used only when
the model needs it, the same question within 10 minutes is answered from a cache, and when the limit
is used up Chiefly carries on without memories instead of waiting.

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
needs the date uses `core/clock.py`. With `PROVIDER_MODE=google` it is ignored (real email has real
dates).

## Project layout (so far)

```
app/
  main.py          the dashboard: login, Connections, Link Telegram, Connect/Disconnect Google
  security.py      login codes, sessions, form tokens, signed cookies
  templates/       the dashboard's pages
core/
  settings.py      settings (from environment / .env), including the guardrail limits
  make_secrets.py  fills SESSION_SECRET and TOKEN_ENCRYPTION_KEY into .env (never shown)
  clock.py         the one place that knows today's date and time
  sensitive.py     finds and hides passwords, one-time codes, bank and card details (rule R6)
  payload.py       the fingerprint of exactly what the owner approves (rule R2)
  send_limits.py   rule R7: 20 emails a day, 5 an hour
executor/
  executor.py      the ONLY code that sends: Approve, Edit, Reject, expiry, crash recovery
db/
  models.py        every database table
  session.py       database connections
  migrations/      Alembic migrations (0001 = ShopAssist, 0002 = Chiefly, 0003 = approval checks,
                   0004 = memory embeddings, 0005 = model call records,
                   0006 = connected Google account)
  seed.py          the fake world, plus the seed report
  init/            SQL run once when the database container is first created
agent/
  loop.py          the agent loop (hand-written): model, tools, limits, cost records
  llm.py           the AI model interface and the Gemini version
  mcp_client.py    connects to the MCP servers; hides owner_id from the model
  context.py       system prompt (with preferences) and chat history
  config.py        reads configs/agent.yaml
  fake_llm.py      a scripted pretend model for tests (and AgentCI)
bot/
  main.py          the Telegram bot (long polling), approval cards, start-up recovery
  handlers.py      what each update and button does; /pause, /resume, /pending
  cards.py         how an approval card looks, built from the database
  text.py          Telegram's message length limit
  access.py        linking tokens; ignored chats go to the audit log
  link.py          prints the one-time link for the owner's chat
configs/agent.yaml models, prompt version and limits
prompts/           the system prompt (versioned files)
integrations/
  mail.py, calendar.py, tasks.py            what Chiefly may do with each service (no delete;
                   sending only by the executor)
  fake_mail.py, fake_calendar.py, fake_tasks.py   fake versions stored in Postgres
  google_mail.py, google_calendar.py, google_tasks.py   real Google versions (read-only so far)
  google_client.py calls Google for the owner: credentials, retries, plain-sentence errors
  google_oauth.py  Connect (Google's sign-in page) and Disconnect (revoke and delete)
  google_check.py  hand check: can Chiefly read the connected account?
  crypto.py        encrypts tokens (Fernet) with TOKEN_ENCRYPTION_KEY
  providers.py     picks fake or Google from PROVIDER_MODE
  notifier.py      logs each new approval (the bot sends its card)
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
  all.py           runs all four servers in one window
tests/             pytest tests
docs/              specification, build prompt, milestone notes, ShopAssist archive
docker-compose.yml
.env.example       every setting, documented (copy to .env)
```

The Social MCP server, real sending through Gmail, scheduled jobs and the other dashboard pages
arrive in later milestones (see the build prompt).

## Troubleshooting

- **`port is already allocated` / port 5432 in use:** another Postgres is running on this computer.
  Stop it, or change the left-hand port in `docker-compose.yml` (e.g. `"127.0.0.1:5433:5432"`) and
  the `5432` in both URLs in `.env`.
- **`password authentication failed`:** the password in `.env` was changed after the database was
  first created. Either put the old one back or start again from an empty database (see above).
- **`Cannot connect to the test database`:** Docker Desktop is not running, or you skipped
  `docker compose up -d --wait db`.
