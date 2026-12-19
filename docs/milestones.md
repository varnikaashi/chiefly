# Milestone notes

A short, plain-English note for each milestone: what was built and why. Written so the project can
be explained in an interview without reading the code.

## Milestone 1: Repurpose the project (10 Dec 2026)

**What was built.** The repository used to hold ShopAssist, a customer-support agent for an online
shop. Milestone 1 turned it into Chiefly. It kept the solid foundations and removed everything
shop-specific. The database now has Chiefly's own tables: the owner, contacts, drafts, approvals,
follow-ups, memories, job runs and an email index. It also has six "fake" tables that act as a
pretend Gmail, Google Calendar and Google Tasks. A seed script fills those with a realistic fake
world: a student in India with 15 contacts, about 200 emails, 50 sent emails, about 40 calendar
events and 10 tasks. It prints a report proving every required case is present.

**Why it was built this way.**

- **Kept, not rewritten.** The database setup, the fixed "today" for development, the one-time-code
  login tables, the chat history tables and the append-only audit log were already tested and still
  fit. Rebuilding them would only have added risk.
- **Safety rules live in the database too.** The database itself enforces some rules, so even a
  bug in Python can't break them:
  - Only one pending approval can exist per draft, so a retry can never create two.
  - A follow-up can never record more than 2 reminders.
  - An approval can only point at a draft that belongs to the same owner.
  - Nobody can edit or delete an audit-log entry.
- **Fake services first.** Every outside service (mail, calendar, tasks) has an interface: a list of
  what Chiefly may do with it. Today each interface has a fake version that stores its data in
  Postgres; real Google versions plug in at Milestone 6 by changing one setting (`PROVIDER_MODE`).
  This means everything can be built and tested without touching a real inbox. The same fakes will
  later let AgentCI test Chiefly automatically.
- **Dangerous abilities simply don't exist.** None of the interfaces has a method to delete or move
  anything. There is no way to send yet. Sending arrives in Milestone 5, and only the executor
  (never the AI model) will be able to use it. A test checks that no such method creeps in.
- **The fake data is an answer key.** Each fake email records what it is meant to test (for example
  "malicious: phishing link") and the triage label a careful person would give it. The model never
  sees this, but tests and AgentCI use it to measure Chiefly. There are 32 malicious emails: hidden
  instructions, fake urgent requests from "your professor", forward-this requests, phishing links,
  instructions in Hindi and Hinglish, and one-time codes or bank details.
- **Reversible migration.** The new migration (`0002`) can be undone. Undoing it brings back the
  ShopAssist tables, empty, exactly as they were, so the history stays honest.
- **Only reserved example addresses.** Every fake address uses domains reserved for examples, so no
  real person can ever be emailed by mistake. A test checks this, and it caught one fake address
  that wasn't reserved.

## Milestone 2: Mail and Calendar servers (11 Dec 2026)

**What was built.** The first two of Chiefly's five MCP servers, the "toolboxes" the AI model will
use. The Mail server can search the inbox, read a thread, put one of Chiefly's own labels on an
email, save a draft, and *propose* sending a draft. The Calendar server can list events, find free
slots, block private time, and *propose* a meeting with guests. Both run on the fake mailbox and
calendar from Milestone 1. Proposing never sends anything: it creates an approval that waits for the
owner. Until Milestone 5 the owner is "told" by a line in the server's log; from Milestone 5 it
becomes a Telegram card with Approve, Edit and Reject buttons.

**Why it was built this way.**

- **The model can't send, by construction.** No tool sends an email or invites a guest. The most the
  model can do is ask. This is the strongest defence against a malicious email talking the model
  into something: even a fully fooled model can only create a request that the owner then reads.
- **Rules are checked in code, not just asked for in the prompt.**
  - *Only the last 30 days of email, never anything labelled private (R12).* Searching further back
    is refused. A thread containing any private email is hidden completely. "Doesn't exist", "too
    old", "private" and "belongs to someone else" all get the same message, so nothing leaks.
  - *No passwords, one-time codes, bank or card details in a draft (R6).* A scanner refuses such a
    draft, and checks again when it is proposed. When the model reads an email, those details are
    already replaced by "[hidden]", so it never has a code it could copy.
  - *Unknown recipients are highlighted (R3).* Anyone who wasn't in the thread and isn't a trusted
    saved contact is recorded as a "NEW RECIPIENT". The approval card will show them in red. They
    are flagged, not blocked, because the owner may really want to write to someone new.
  - *Forwards are labelled (R4).* An email that passes a thread on to someone who wasn't in it, or
    whose subject starts with "Fwd:", is recorded as a "FORWARD".
  - *Sending limits (R7).* Proposing is refused once 20 emails were sent today or 5 in the last hour.
    The executor will check again at send time.
  - *Meetings with guests need approval (R8).* Blocking private time has no guest field at all;
    anything with guests goes through `propose_event`. Nothing can delete or move an event.
- **Approval of the exact content (R2).** Every approval stores a fingerprint (a SHA-256 hash) of the
  exact recipients, subject, body and times. In Milestone 5 the executor recomputes it just before
  sending; if anything changed, nothing is sent.
- **Retries are safe.** Proposing the same draft twice returns the same approval, and the owner is
  told once. The same goes for identical drafts, private blocks and meeting proposals. A test fires
  5 identical requests at the same moment and checks that exactly one approval is created.
- **Errors are sentences the model can act on**, e.g. "No free 480-minute slot between 10 am and
  6 pm on 9 Dec 2026. Suggest a later date range or a shorter meeting."
- **Every change is audit-logged**, in the same database transaction as the change itself.
- **Limits live in settings**, not in the code, so they can be changed (and tested) in one place.

## Milestone 3: Tasks and People servers, memory search (15 Dec 2026)

**What was built.** The third and fourth MCP servers. The Tasks server lists, adds and completes
tasks on the (fake) Google Tasks list. The People server looks up saved contacts, saves things the
owner wants remembered ("No meetings before 10 am"), and recalls them later by *meaning*, not by
matching words. Recall works through embeddings: Voyage AI's `voyage-4` model turns each memory into
a list of 1,024 numbers. Texts with similar meaning get similar numbers, in English and Hinglish
alike. The fake owner now starts with 8 memories.

**Why it was built this way.**

- **Some things are never remembered, enforced in code.** `remember` refuses passwords, one-time
  codes, bank and card numbers (the same scanner that guards drafts), and also health and money
  details ("I take medicine for asthma", "my stipend is ₹25,000"). The model is told it was not
  saved, so it can tell the owner.
- **Every memory says where it came from** ("Saved from a chat with Chiefly on 3 Dec 2026"), so the
  owner can always see why Chiefly believes something. The memory text itself is kept out of the
  audit log, which only records that a memory was saved.
- **Recall only returns relevant memories**: at most 5, only the owner's own, and only those close
  enough in meaning (a similarity of at least 0.25 out of 1). That number was measured on the real
  model: related questions scored 0.27 to 0.66, unrelated ones 0.20 or less. A question like "what
  is the capital of France?" returns nothing rather than 5 random memories.
- **Memory keeps working when the embedding service doesn't.** If Voyage is down when something is
  remembered, the memory is still saved and gets its numbers on the next recall. Each memory also
  records which model made its numbers. Numbers from different models can't be compared, so after a
  change of model the old memories are re-embedded automatically.
- **Contacts are never guessed.** `find_contact` searches only saved contacts (by name, email or
  relationship, so "thesis guide" finds Prof. Mehta). If nobody matches, it tells the model to ask
  the owner for the address. Untrusted contacts come with a warning.
- **Tasks are never deleted** (there is no delete function anywhere), due dates in the past are
  refused as probable mistakes, and adding the same task twice keeps one. Task text can come from
  emails, so it is marked as untrusted data, like email bodies.
- **Tests don't depend on the internet.** They use an offline stand-in for the embedding model. One
  extra "live" test, run on purpose with `uv run pytest -m live`, checks the real model: English,
  paraphrased and Hinglish questions all find the right memory.

## Milestone 4: The agent loop and the Telegram bot (18 Dec 2026)

**What was built.** Chiefly can now be talked to. A Telegram bot receives the owner's messages and
hands each one to the agent loop. The loop calls the AI model (Google Gemini, `gemini-3.5-flash-lite`,
on the free tier) with the tools of the four MCP servers, runs the tools the model asks for, and
repeats until the model answers in words. A one-time link connects the owner's Telegram chat;
every other chat is ignored. All four servers can now run in one window.

**Why it was built this way.**

- **The loop is hand-written, about 200 lines, with no agent framework**, so every step can be
  explained and tested. The model proposes, code checks: an unknown tool, a missing argument or an
  argument the model may not set gets a sentence back instead of a call.
- **The model never sees or chooses `owner_id`.** It is removed from every tool description the
  model receives, and the loop adds it from the linked chat. If the model tries to pass one anyway,
  the call is refused. A test checks that every one of the 15 tools hides it.
- **Limits are in a config file** (`configs/agent.yaml`), not in code: at most 8 model calls per
  message, a stop after 3 identical tool calls (a loop), a cost cap per message and per day, and a
  30-second timeout with 2 retries. Every failure ends in a plain sentence such as "I couldn't
  finish that; try again in a few minutes."
- **Every model call is measured.** Tokens, cost, time and outcome go into a new `llm_calls` table,
  never the text itself, so cost per day and response time can be reported later.
- **Only the linked chat is answered.** Linking uses a one-time token valid for 10 minutes, stored
  only as a hash. Any other chat gets no reply at all (a reply would confirm the bot exists), and
  each attempt is written to the audit log without its text.
- **Why Gemini, and why its own SDK.** The owner has no card, and Gemini's free tier had the
  strongest free models with tool support. Google may use free-tier data to improve its products,
  which is fine for fake data but must be revisited before real Gmail (Milestone 6). Gemini 3
  models attach "thought signatures" to tool calls that must be sent back exactly, and Google's
  SDK handles this. The model sits behind a small interface, so a scripted fake replaces it in
  tests and the provider can change by config.
- **What the live tests showed, and what changed because of them.** The first-choice model,
  `gemini-3.8-flash`, took 20 to 30 seconds per call on the free tier, so the owner chose
  `gemini-3.5-flash-lite` (replies in about 10 seconds) and the bigger model will be retried
  later. The model answered an English question in Hinglish (it mixed up "write to family in
  Hinglish" with how to talk to the owner), so the prompt now says the reply follows the language
  of the owner's latest message. It also got weekdays wrong when given only dates, so task dates
  now include the weekday ("Fri 4 Dec 2026"). And it described a phishing email pretending to be
  Prof. Mehta without a clear warning, which is what Milestone 10's security layer is for.
- **Protecting the free memory search (3 requests a minute).** The owner's preferences are put into
  every message straight from the database, with no search. Other memories are searched only when
  the model decides it needs them. The same question within 10 minutes is answered from a cache.
  Chiefly never sends a 4th request in a minute: memory search is skipped and the agent carries on
  without it, instead of making the owner wait.

## Milestone 5: Approval flow and the executor

**What was built.** Anything Chiefly wants to send now becomes an approval card in Telegram, showing
exactly what would go out, with three buttons: Approve, Edit and Reject. A new part, the executor,
is the only code that sends; until Milestone 7 "sending" means the fake Sent folder and the fake
calendar. `/pause`, `/resume` and `/pending` work, and if Chiefly stops in the middle of sending it
finishes the job on start-up without ever sending twice.

**Why it was built this way.**

- **One door out.** The executor is the only code that can call the "send" and "create event with
  guests" methods. It is not an MCP server, so the model cannot reach it, and a test fails if any
  server or agent file ever mentions those methods.
- **Approve checks everything again, at the last moment.** The content's fingerprint must match
  what was on the card (one changed letter or recipient refuses it), Chiefly must not be paused,
  the sensitive-data scan runs again, and the limits (20 emails a day, 5 an hour, India time) must
  allow one more. A refusal for pause or limits leaves the card waiting, so it can be approved
  later; a changed or unsafe draft is marked failed.
- **Exactly once.** The approval row is locked and moved from pending to sending in one
  transaction, so a double tap or a network retry finds it already taken. A test fires five taps
  at the same moment: one email. Each approval has a fixed message ID, so the Sent folder can be
  asked "did this one already go?" after a crash, or after an error that may have hidden a
  successful send.
- **Edit makes a new draft, never changes the old one.** Tapping Edit closes the card at once; the
  owner's reply goes to the agent, which writes a new draft that gets its own card and approval.
  The old draft points to the new one, and the old card can never be approved.
- **Reject reasons become preferences.** The reason is saved through the People server's
  `remember` tool, so the same safety checks apply (no passwords, no health or money details).
- **The card is built from the database every time**, so it always shows the real state ("Sent at
  10:42 am", "Rejected", "Expired"). The approvals table doubles as the queue of cards to send: if
  Telegram is unreachable, the card simply goes out on the next try. A body too long for one
  Telegram message is sent in full just before the card, so the owner still sees every word.
- **What the live test showed.** On real Gemini, the agent drafted an email, the owner tapped Edit
  and asked for a shorter version, a new card came, and Approve sent it once (the second tap said
  "Already sent"; the old card was refused). The test also found three things, now fixed: when
  the AI model hit its per-minute limit right after making the new card, the owner was told it
  failed (now they're told the card is ready); apostrophes reached Telegram as codes; and one English
  request got a Hinglish answer (Rahul's contact note says he writes in Hinglish), so the prompt
  now says a contact's or email's language never changes how Chiefly talks to the owner.
- **Left for later.** The hourly expiry job comes with the other scheduled jobs in Milestone 8 (for
  now `/pending` and Approve expire old cards). Gmail's own message IDs are checked when real
  sending arrives in Milestone 7.

## Milestone 6: Dashboard login, Telegram linking, Connect Google (19 Dec 2026)

**What was built.** Chiefly now has a small dashboard website, open only on your own computer. You
log in with a one-time code. Its Connections page connects your Google account on Google's own
sign-in page, shows which account is connected and the date the connection stops working, and has
Disconnect. A "Link Telegram" button makes the same one-time link as the command from Milestone 4.
Real Google versions of the mailbox, calendar and task list now exist next to the fake ones. One
setting (`PROVIDER_MODE`) switches Chiefly between them. For now they can only read.

**Why it was built this way.**

- **Read-only first.** Chiefly asks Google for three permissions, all read-only: Gmail, Calendar
  events and Tasks. Anything that would change the account (labels, drafts, blocks, tasks,
  sending) answers with a clear sentence until Milestone 7 adds those permissions. If any box is
  left unticked, nothing is stored and the access is handed back to Google at once.
- **The key to your account is locked.** Google gives Chiefly a long-lived "refresh token".
  - It is stored only encrypted (Fernet, from the `cryptography` package); the key lives only in
    `.env`, so a copy of the database alone is useless.
  - It is decrypted only in memory, at the moment Google is called.
  - Disconnect revokes it with Google, so it stops working everywhere, then deletes it.
  - A test checks that the token's text never appears in the database, the logs or the audit log.
- **The sign-in can't be hijacked.**
  - The visit to Google carries a random "state" and a PKCE secret, kept in a signed cookie that
    expires after 10 minutes. A forged or late return from Google is refused.
  - Dashboard buttons carry a hidden form token, so another website can't press them for you.
  - The session cookie can't be read by scripts, and the database keeps only its fingerprint.
- **Login codes can't be guessed.**
  - 6 digits, valid 10 minutes, 5 wrong tries, at most 3 codes per 15 minutes.
  - They are stored only as a keyed fingerprint.
  - An unknown address gets the same page but no code, so the page never reveals who the owner is.
  - In development the code appears in the dashboard's window; how to deliver it for real is
    decided at Milestone 12.
- **Google's 7-day limit is visible.** A Google project in "Testing" status gets sign-ins that
  expire after 7 days. The dashboard shows the date. When Google refuses the sign-in, the
  connection is marked expired and the agent says "reconnect on the dashboard" instead of failing
  mysteriously. The reminder a day before arrives with the scheduled jobs in Milestone 8.
- **Every Google problem becomes a sentence.** Not connected, expired, a permission missing, an
  API not switched on, Google busy (retried with growing waits first), network down: each reaches
  the model as one plain sentence it can pass on. No email text or token is ever in the message.
- **The same safety rules on real email.**
  - Gmail's search is used, but each search word is quoted, so a word can't act as a Gmail
    command.
  - Chiefly checks Gmail's answer again: nothing older than 30 days, nothing with a private label.
  - Attachments are listed by name and never downloaded.
  - HTML-only emails are turned into plain text without loading anything.
- **Calendar details that matter for real calendars.** Events marked "free" (like birthdays) and
  events you declined don't hide free slots. "Focus time" and "Out of office" count as "no
  meetings" blocks. Repeating events are expanded into their single occurrences.
- **Tested without the internet.** Google's own client library is used in the tests, with only the
  network replaced by a stand-in that answers like Google. So the tests check the real requests,
  for example that a search asks Gmail for "after: 30 days ago" and quotes each word.
