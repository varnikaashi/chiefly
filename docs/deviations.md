# Deviations from the specification

Every place where Chiefly does something different from [`spec.md`](spec.md) or
[`BUILD_PROMPT.md`](BUILD_PROMPT.md), with the reason. It is updated in every milestone.

Each entry says whether you agreed to it ("Agreed", with the date) or whether it was my own
choice in a detail the documents left open ("My choice"). For a "My choice" entry, tell me if
you'd like it changed.

Things that are simply not built yet (for example `/brief` before Milestone 8) are not listed;
only things that work differently from what the documents describe.

## Milestone 1: Repurpose the project

**1. The audit log has new columns.**
- *Documents:* `audit_log` is "kept from ShopAssist".
- *Chiefly:* it keeps the append-only protection but now records `owner_id`, `actor` (owner,
  agent, executor, job or system), `action`, `target` and `details`. Deleting or changing
  entries fails even when no row matches.
- *Why:* ShopAssist's columns described customers and refunds, which Chiefly doesn't have.
- *Agreed* 10 Dec 2026.

**2. Working hours are two columns.**
- *Documents:* `owners.working_hours` (one field).
- *Chiefly:* `working_hours_start` and `working_hours_end`.
- *Why:* the database itself can then refuse an end time before the start time.
- *My choice.*

**3. A few extra columns that the documents don't list.**
- *Chiefly:*
  - `login_codes.created_at`, needed to limit how many codes can be requested.
  - `connections.connected_at`.
  - `conversations.language`.
  - On the fake emails, `scenario` and `expected_label`: the "answer key" saying what each fake
    email tests and how a careful person would triage it. The model never sees it.
- *Why:* each one is needed by a check, a limit or a later test.
- *My choice.*

**4. The dashboard login code is not emailed during development.**
- *Spec:* the code is "sent to your own email".
- *Chiefly:* the code is printed in the dashboard's own log while Chiefly runs on your laptop.
  `BUILD_PROMPT.md` allows this; how to deliver it for real is proposed at Milestone 12.
- *Agreed* 10 Dec 2026.

## Milestone 2: Mail and Calendar servers

**5. Two tools take an extra `reason` input.**
- *Documents:* `create_draft` takes thread, recipients, subject and body; `propose_event` takes
  title, times, guests and note.
- *Chiefly:* both also take a one-line `reason`, shown as **Why** on the approval card.
- *Why:* the card must say why Chiefly drafted it, and only the model knows. Migration 0003 also
  added `drafts.provider_draft_id`, `approvals.new_recipients` and `approvals.forward` to store
  what the card shows.
- *Agreed* 11 Dec 2026.

**6. New recipients and forwards are flagged, never blocked.**
- *Spec (R3):* "Replies go only to people already in the thread or saved contacts".
- *Chiefly:* anyone else is allowed but marked NEW RECIPIENT on the card. A forward is marked
  FORWARD.
- *Why:* you may really want to write to someone new. The card makes it impossible to miss.
- *Agreed* 11 Dec 2026.

**7. Untrusted saved contacts count as new recipients.**
- *Spec:* saved contacts are fine to write to.
- *Chiefly:* only *trusted* saved contacts are; an untrusted one is also flagged NEW RECIPIENT.
- *Why:* untrusted contacts are the ones a malicious email might try to reach.
- *Agreed* 11 Dec 2026.

**8. A thread with any private email is hidden completely.**
- *Spec (R12):* skip labels you mark private.
- *Chiefly:* if even one email in a thread has a private label, the whole thread is hidden.
- *Why:* other emails in the thread often quote the private one.
- *My choice* (stricter than the spec).

## Milestone 3: Tasks and People servers, memory

**9. `remember` refuses health and money details from anywhere.**
- *Spec:* never store health and money details "from your emails".
- *Chiefly:* they are refused whatever their source, including something said in the chat.
- *Why:* simpler and safer; nothing about health or money needs remembering for Chiefly's jobs.
- *My choice* (stricter than the spec).

**10. `find_contact` also searches by relationship.**
- *Spec:* by name or email.
- *Chiefly:* "thesis guide" also finds Prof. Mehta.
- *Why:* you talk about people by role as often as by name.
- *My choice.*

**11. `create_task` refuses past due dates and keeps a repeated task once.**
- *Spec:* not mentioned.
- *Why:* a past due date is almost always a mistake (a wrong year, say). A retry shouldn't make
  two identical tasks.
- *My choice.*

**12. Each memory records which embedding model made its numbers.**
- *Spec:* `memories` has no such column.
- *Chiefly:* adds `embedding_model`.
- *Why:* numbers from different models can't be compared, so after a change of model Chiefly
  knows which memories to redo.
- *My choice.*

## Milestone 4: Agent loop and Telegram bot

**13. Memories are not searched on every message.**
- *Build prompt (Section 11, step 2):* load the relevant memories (`recall`) for each message.
- *Chiefly:* your saved preferences (up to 20) go into every message straight from the database.
  Other memories are searched only when the model decides it needs them. The same question
  within 10 minutes is answered from a cache. When the 3-a-minute limit is reached, Chiefly
  carries on without memories.
- *Why:* the free Voyage plan allows only 3 searches a minute.
- *Agreed* 18 Dec 2026 (you asked for this protection).

**14. The main model is `gemini-3.5-flash-lite`, not `gemini-3.8-flash`.**
- *Build prompt:* `gemini-3.8-flash` was the first choice.
- *Why:* on the free tier it took 20–30 seconds per call on 18 Dec. It still failed on 19 Dec
  ("high demand"). It is retried at the start of each milestone.
- *Agreed* 18 Dec 2026.

**15. An extra table, `llm_calls`.**
- *Documents:* no such table.
- *Chiefly:* one row per model call: tokens, cost, time and outcome, never the text.
- *Why:* the spec asks for cost per day and response time to be tracked. This is where those
  numbers come from.
- *My choice.*

**16. Extra limits in `configs/agent.yaml`.**
- *Build prompt:* lists model calls per message, loop detection, cost caps and timeouts.
- *Chiefly also has:*
  - at most 8 model requests a minute, kept under Gemini's free-tier limit;
  - long tool results cut at 12,000 characters;
  - the model sees the last 20 messages of the chat;
  - a new conversation starts after 12 quiet hours.
- *Why:* to stay inside the free tier and keep each request small.
- *My choice.*

## Milestone 5: Approval flow and executor

**17. The bot sends the approval cards, not the MCP servers.**
- *Build prompt (Section 9):* `propose_*` tools hand the approval to a notifier, which sends the
  Telegram card from Milestone 5.
- *Chiefly:* the servers' notifier still only writes a log line. The bot sends every pending
  approval that has no card yet: after each message, at start-up and every 30 seconds.
- *Why:* the MCP servers never need the Telegram token. If Telegram is unreachable, the card is
  simply sent on the next try.
- *My choice.*

**18. On Approve, the checks run before the approval is claimed.**
- *Build prompt (Section 12, step 3):* move `pending → approved → sending`, checking pause, hash,
  limits and the sensitive-data scan.
- *Chiefly:* in one locked transaction it checks first, then claims it.
  - A refusal because you're paused or a limit is reached leaves the card waiting, so you can
    approve it later.
  - A changed or unsafe draft is marked failed.
- *Why:* the documents don't say what a refused Approve should do. Losing a card just because
  you were paused seemed wrong.
- *My choice.*

**19. Edit closes the old card at once.**
- *Build prompt:* the old approval becomes `edited` once the new draft and approval exist.
- *Chiefly:* it becomes `edited` the moment you tap Edit.
- *Why:* the old card can never be approved while the new version is being written. If the
  rewrite fails, you're told, and nothing can go out by mistake.
- *My choice.*

**20. The hourly expiry job comes in Milestone 8.**
- *Documents:* an hourly job expires approvals after 48 hours.
- *Chiefly (until Milestone 8):* old approvals are expired when you use `/pending` or tap
  Approve, and `/pending` tells you how many expired.
- *Why:* all the scheduled jobs are built together in Milestone 8.
- *My choice* (temporary).

**21. Telegram can't colour or grey out text.**
- *Spec:* new addresses "in red"; expired cards "greyed out".
- *Chiefly:* a red circle 🔴 and bold **NEW RECIPIENT**. An expired card loses its buttons and
  shows "⌛ Expired".
- *Why:* Telegram messages have no colours.
- *My choice.*

**22. A very long email is shown in parts.**
- *Spec:* the card shows the full body.
- *Chiefly:* a body too long for one Telegram message (4,096 characters) is sent in full, in
  parts, just before the card.
- *Why:* Telegram's size limit. You still see every word before you approve.
- *My choice.*

## Milestone 6: Dashboard login, Telegram linking button, Connect Google

**23. With real Google, "private changes" also wait for Milestone 7.**
- *Documents:* labelling an email, a private calendar block and adding or completing a task are
  automatic (level 3). The build prompt also says to ask for read-only scopes first.
- *Chiefly:* with `PROVIDER_MODE=google`, those tools answer "Chiefly can only read your Google
  account for now". They work as before with the fake world.
- *Why:* they need write permissions, which arrive with the send/compose scopes in Milestone 7.
- *My choice* (a consequence of read-only first).

**24. Connecting needs all three permissions.**
- *Documents:* not mentioned.
- *Chiefly:* if you untick any box on Google's page, nothing is stored and the half-made access
  is given back to Google at once.
- *Why:* a half-working connection would fail later with confusing errors.
- *My choice.*

**25. The pinned development date is ignored with real Google.**
- *Documents:* `FIXED_TODAY` is "development only".
- *Chiefly:* with `PROVIDER_MODE=google` the real date is used even if `FIXED_TODAY` is set. The
  Google connection's expiry date always uses the real date.
- *Why:* with a pinned 3 Dec date, "the last 30 days" would hide all of your real recent email.
- *My choice.*

**26. Calendar events marked "free", and events you declined, don't block free slots.**
- *Spec:* `find_free_slots` respects working hours and "no meetings" blocks.
- *Chiefly:* a birthday marked "free" in Google Calendar, or a meeting you declined, no longer
  hides free time. They are still listed.
- *Why:* otherwise an all-day birthday would block the whole day.
- *My choice.*

**27. What counts as a "no meetings" block in Google Calendar.**
- *Documents:* not defined for real calendars.
- *Chiefly:* Google's "Focus time" and "Out of office" events, and any event whose title contains
  "no meetings".
- *My choice.*

**28. Gmail search uses Gmail's own search, then double-checks.**
- *Documents:* `search_emails(query, days_back ≤ 30, label?)`.
- *Chiefly:*
  - Each word is quoted, so words like "in:trash" can't act as Gmail search commands.
  - After Gmail answers, Chiefly checks again that nothing is older than 30 days or carries a
    private label (R12).
  - Word matching follows Gmail's rules, so it can differ slightly from the fake mailbox.
- *My choice.*

**29. The connection records which Google account it is.**
- *Documents:* `connections` has no such column.
- *Chiefly:* migration 0006 adds `account_email`, shown as "Connected as ..." on the dashboard.
  It is read using the read-only Gmail permission.
- *My choice.*

**30. Disconnect when Google can't be reached.**
- *Spec:* Disconnect deletes the token and revokes it with Google.
- *Chiefly:* if Google can't be reached, the token is still deleted here. The dashboard tells you
  to remove Chiefly at myaccount.google.com/permissions to be sure.
- *My choice.*

**31. Extra dashboard limits.**
- *Chiefly:* at most 3 login codes per address per 15 minutes; a login lasts 24 hours; every
  button needs a hidden form token.
- *Why:* they stop guessing and stop other websites pressing the buttons for you.
- *My choice.*

## Known gaps against the targets (not design changes)

- **A meeting proposed on real Google can't go out yet.** With `PROVIDER_MODE=google`, Approve on a
  meeting card ends in "Failed: invitations ... not switched on yet (Milestone 7)". Nothing is
  sent.

- **Response time.** The spec's target is under 5 seconds (median). On the Gemini free tier
  answers take about 6–10 seconds.
- **Crash recovery for real Gmail.** It relies on finding a sent email by its fixed Message-ID.
  That is confirmed against Gmail's documentation, and tested, when real sending arrives in
  Milestone 7.
