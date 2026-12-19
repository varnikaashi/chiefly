"""GoogleMail: the MailProvider interface on the owner's real Gmail (read-only for now).

Milestone 6 connects Gmail with the read-only scope, so this provider can search,
read threads and list sent email. Labelling, drafts and sending raise a plain
sentence instead ("Chiefly can only read ... for now"); they arrive in Milestone 7.

How Gmail is mapped onto the interface:
- IDs are Gmail's own message and thread IDs.
- Labels are given by name ("Private", "INBOX"), so the private-label rule (R12)
  works the same as with the fake mailbox.
- The body is the plain-text part; if an email only has HTML, its tags are removed.
  Attachments are listed by file name only and never downloaded.
- Search words are matched by Gmail's own search, each word quoted, so a word can't
  act as a Gmail search command (such as "older_than:" or "in:trash").

Two safety rules are checked again here, after Gmail answered, instead of trusting
the search alone: nothing older than `since` (R12), and nothing with an excluded
(private) label.
"""

import asyncio
import base64
import html
import re
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr
from typing import Any

from core import clock
from integrations.errors import NotFoundError, SendError
from integrations.google_client import GMAIL_READ, GoogleClient, read_only
from integrations.mail import EmailMessage, MailDraft

# Gmail's own labels for messages Chiefly should never treat as received email.
_SKIP = {"DRAFT", "SPAM", "TRASH", "CHAT"}
LABEL_CACHE_SECONDS = 300
PARALLEL_FETCHES = 8  # emails fetched at the same time (Gmail allows far more)


# --- Reading Gmail's message format -------------------------------------------------


def _header(headers: list[dict[str, str]], name: str) -> str:
    for header in headers:
        if header.get("name", "").lower() == name.lower():
            return header.get("value", "")
    return ""


def _decode(data: str, charset: str | None) -> str:
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:  # an unknown charset name
        return raw.decode("utf-8", errors="replace")


def _charset(part: Mapping[str, Any]) -> str | None:
    content_type = _header(part.get("headers", []), "Content-Type")
    match = re.search(r'charset="?([\w-]+)"?', content_type, re.IGNORECASE)
    return match.group(1) if match else None


def html_to_text(markup: str) -> str:
    """Readable text from an HTML email (no links are followed, nothing is loaded)."""
    text = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", "", markup)
    text = re.sub(r"(?i)<br\s*/?>|</?(p|div|tr|li|ul|ol|table|h[1-6])\b[^>]*>", "\n", text)
    text = re.sub(r"(?i)</?(td|th)\b[^>]*>", " ", text)
    text = re.sub(r"<[^>]+>", "", text)  # inline tags such as <b> just disappear
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _walk(part: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    parts = [part]
    for child in part.get("parts", []) or []:
        parts.extend(_walk(child))
    return parts


def body_and_attachments(payload: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    """The plain-text body (or HTML turned into text) and the attachment file names."""
    plain: list[str] = []
    markup: list[str] = []
    attachments: list[str] = []
    for part in _walk(payload):
        if part.get("filename"):
            attachments.append(str(part["filename"]))
            continue
        data = (part.get("body") or {}).get("data")
        if not data:
            continue
        mime = str(part.get("mimeType", "")).lower()
        if mime == "text/plain":
            plain.append(_decode(data, _charset(part)))
        elif mime == "text/html":
            markup.append(_decode(data, _charset(part)))
    if plain:
        body = "\n\n".join(text.strip() for text in plain)
    else:
        body = "\n\n".join(html_to_text(text) for text in markup)
    return body, tuple(attachments)


def parse_message(raw: Mapping[str, Any], label_names: Mapping[str, str]) -> EmailMessage:
    """One Gmail message (format=full) as an EmailMessage."""
    payload = raw.get("payload") or {}
    headers = payload.get("headers", [])
    from_name, from_address = parseaddr(_header(headers, "From"))
    label_ids = list(raw.get("labelIds", []))
    body, attachments = body_and_attachments(payload)

    def addresses(name: str) -> tuple[str, ...]:
        return tuple(
            address.lower() for _, address in getaddresses([_header(headers, name)]) if address
        )

    return EmailMessage(
        message_id=str(raw["id"]),
        thread_id=str(raw["threadId"]),
        from_name=from_name or from_address,
        from_address=from_address.lower(),
        to=addresses("To"),
        cc=addresses("Cc"),
        subject=_header(headers, "Subject"),
        body=body,
        when=datetime.fromtimestamp(int(raw.get("internalDate", 0)) / 1000, UTC),
        attachments=attachments,
        labels=tuple(sorted(label_names.get(label, label) for label in label_ids)),
        from_owner="SENT" in label_ids,
    )


def search_query(since: datetime, words: str | None) -> str:
    """Gmail search text: received after `since`, every word quoted (no search commands)."""
    terms = [f"after:{int(since.timestamp())}", "-from:me", "-in:chats"]
    # Quoted, a word is only text: "older_than:1y" or "in:trash" can't change the search.
    for word in re.findall(r"[^\s\"():{}<>\[\]]+", words or ""):
        word = word.lstrip("-+~")  # a leading "-" would mean "without this word"
        if word:
            terms.append(f'"{word}"')
    return " ".join(terms)


# --- The provider -------------------------------------------------------------------


class GoogleMail:
    """The MailProvider interface on the owner's Gmail."""

    def __init__(self, client: GoogleClient) -> None:
        self._client = client
        self._labels: dict[int, tuple[datetime, dict[str, str]]] = {}

    async def _call(self, owner_id: int, make_request: Any) -> Any:
        return await self._client.execute(owner_id, "gmail", "v1", GMAIL_READ, make_request)

    async def label_names(self, owner_id: int) -> dict[str, str]:
        """Gmail's label IDs and names (kept for 5 minutes)."""
        now = clock.real_now()
        cached = self._labels.get(owner_id)
        if cached is not None and (now - cached[0]).total_seconds() < LABEL_CACHE_SECONDS:
            return cached[1]
        answer = await self._call(owner_id, lambda s: s.users().labels().list(userId="me"))
        names = {str(label["id"]): str(label["name"]) for label in answer.get("labels", [])}
        self._labels[owner_id] = (now, names)
        return names

    async def _list_ids(
        self, owner_id: int, query: str, limit: int, label_id: str | None = None
    ) -> list[str]:
        def request(service: Any) -> Any:
            kwargs: dict[str, Any] = {"userId": "me", "q": query, "maxResults": limit}
            if label_id is not None:
                kwargs["labelIds"] = [label_id]
            return service.users().messages().list(**kwargs)

        answer = await self._call(owner_id, request)
        return [str(item["id"]) for item in answer.get("messages", [])]

    async def _fetch(self, owner_id: int, ids: list[str]) -> list[EmailMessage]:
        """Full messages for these IDs, fetched a few at a time. Vanished ones are skipped."""
        names = await self.label_names(owner_id)
        gate = asyncio.Semaphore(PARALLEL_FETCHES)

        async def one(message_id: str) -> EmailMessage | None:
            async with gate:
                try:
                    raw = await self._call(
                        owner_id,
                        lambda s: (
                            s.users().messages().get(userId="me", id=message_id, format="full")
                        ),
                    )
                except NotFoundError:
                    return None
            return parse_message(raw, names)

        found = await asyncio.gather(*(one(message_id) for message_id in ids))
        return [message for message in found if message is not None]

    async def search(
        self,
        owner_id: int,
        *,
        since: datetime,
        query: str | None = None,
        label: str | None = None,
        exclude_labels: Collection[str] = (),
        limit: int = 20,
    ) -> list[EmailMessage]:
        label_id = None
        if label is not None:
            names = await self.label_names(owner_id)
            matches = [i for i, name in names.items() if name.lower() == label.lower()]
            if not matches:
                return []
            label_id = matches[0]
        # Ask for a few more than needed: some may be dropped by the checks below.
        ids = await self._list_ids(
            owner_id, search_query(since, query), min(100, limit * 2), label_id
        )
        excluded = {name.lower() for name in exclude_labels}
        kept = [
            message
            for message in await self._fetch(owner_id, ids)
            if message.when >= since  # rule R12, checked again here
            and not any(name.lower() in excluded for name in message.labels)
            and not _SKIP.intersection(message.labels)
            and not message.from_owner
        ]
        kept.sort(key=lambda message: message.when, reverse=True)
        return kept[:limit]

    async def get_message(self, owner_id: int, message_id: str) -> EmailMessage:
        found = await self._fetch(owner_id, [message_id])
        if not found or "DRAFT" in found[0].labels:
            raise NotFoundError(f"No email {message_id} was found.")
        return found[0]

    async def get_thread(self, owner_id: int, thread_id: str) -> list[EmailMessage]:
        names = await self.label_names(owner_id)
        raw = await self._call(
            owner_id, lambda s: s.users().threads().get(userId="me", id=thread_id, format="full")
        )
        messages = [parse_message(item, names) for item in raw.get("messages", [])]
        messages = [m for m in messages if not _SKIP.intersection(m.labels)]
        if not messages:
            raise NotFoundError(f"No email thread {thread_id} was found.")
        return sorted(messages, key=lambda message: (message.when, message.message_id))

    async def list_sent(self, owner_id: int, *, limit: int = 50) -> list[EmailMessage]:
        ids = await self._list_ids(owner_id, "in:sent", limit)
        sent = await self._fetch(owner_id, ids)
        return sorted(sent, key=lambda message: message.when, reverse=True)

    async def find_sent(self, owner_id: int, message_id: str) -> str | None:
        """Gmail's ID of a sent email with this Message-ID header (crash recovery).

        Uses Gmail's `rfc822msgid:` search; confirmed with real sending in Milestone 7.
        """
        ids = await self._list_ids(owner_id, f"rfc822msgid:{message_id.strip('<>')}", 1)
        return ids[0] if ids else None

    # --- Changes: not allowed with read-only access (Milestone 7) ---

    async def add_label(self, owner_id: int, message_id: str, label: str) -> bool:
        raise read_only("label emails")

    async def create_draft(
        self,
        owner_id: int,
        *,
        thread_id: str | None,
        to: Collection[str],
        cc: Collection[str] = (),
        subject: str,
        body: str,
    ) -> MailDraft:
        raise read_only("save drafts in Gmail")

    async def get_draft(self, owner_id: int, draft_id: str) -> MailDraft:
        raise NotFoundError(f"No draft {draft_id} was found.")  # Chiefly saves none yet

    async def send(
        self,
        owner_id: int,
        *,
        message_id: str,
        thread_id: str | None,
        to: Collection[str],
        cc: Collection[str],
        subject: str,
        body: str,
    ) -> str:
        raise SendError(
            "Sending through Gmail is not switched on yet (Milestone 7). Nothing was sent.",
            retryable=False,
        )
