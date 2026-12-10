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
