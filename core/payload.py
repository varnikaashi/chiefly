"""The fingerprint of exactly what the owner approves (rule R2).

When an approval is created, Chiefly stores a SHA-256 hash of the draft's
content in a fixed (canonical) form. Just before sending, the executor
(Milestone 5) recomputes it from the draft; if even one character, recipient
or time changed, the hashes differ and nothing is sent.

Canonical means: the same content always gives the same text to hash, whatever
order the recipients were typed in or how their capitals were written.
"""

import hashlib
import json
from collections.abc import Collection
from datetime import UTC, datetime


def _addresses(addresses: Collection[str]) -> list[str]:
    return sorted({address.strip().lower() for address in addresses})


def _moment(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def payload_hash(
    *,
    kind: str,
    recipients: Collection[str],
    cc: Collection[str],
    subject: str | None,
    body: str,
    thread_id: str | None,
    event_start: datetime | None = None,
    event_end: datetime | None = None,
) -> str:
    """64 lowercase hex characters identifying this exact content."""
    canonical = {
        "kind": kind,
        "recipients": _addresses(recipients),
        "cc": _addresses(cc),
        "subject": subject,
        "body": body,
        "thread_id": thread_id,
        "event_start": _moment(event_start),
        "event_end": _moment(event_end),
    }
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
