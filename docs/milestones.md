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
