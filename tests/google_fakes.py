"""A stand-in for Google's servers, for testing the Google providers without the internet.

`FakeGoogle` answers HTTP requests made by Google's own client library, by URL
pattern, with JSON shaped like Google's real answers. It records every request,
so tests can check what was asked (for example the Gmail search text).
"""

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httplib2


@dataclass
class Asked:
    method: str
    path: str
    query: dict[str, list[str]]


@dataclass
class FakeGoogle:
    """Routes, checked in order: method, path regex and (optionally) a piece of the
    query string -> status and JSON answer."""

    routes: list[tuple[str, str, str, int, Any]] = field(default_factory=list)
    asked: list[Asked] = field(default_factory=list)

    def on(
        self, method: str, path: str, answer: Any, status: int = 200, query: str = ""
    ) -> "FakeGoogle":
        self.routes.append((method, path, query, status, answer))
        return self

    def http(self) -> "FakeHttp":
        return FakeHttp(self)

    def queries(self, path_part: str) -> list[dict[str, list[str]]]:
        return [asked.query for asked in self.asked if path_part in asked.path]


class FakeHttp:
    """The tiny part of httplib2.Http that Google's client library uses."""

    def __init__(self, google: FakeGoogle) -> None:
        self._google = google

    def request(
        self,
        uri: str,
        method: str = "GET",
        body: Any = None,
        headers: Any = None,
        redirections: int = 5,
        connection_type: Any = None,
    ) -> tuple[httplib2.Response, bytes]:
        parts = urlsplit(uri)
        self._google.asked.append(Asked(method, parts.path, parse_qs(parts.query)))
        for route_method, pattern, query, status, answer in self._google.routes:
            if route_method == method and re.search(pattern, parts.path) and query in parts.query:
                content = json.dumps(answer).encode()
                return httplib2.Response({"status": status, "content-type": "application/json"}), (
                    content
                )
        error = {"error": {"code": 404, "message": "Not found", "errors": [{"reason": "notFound"}]}}
        return httplib2.Response({"status": 404}), json.dumps(error).encode()


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def gmail_message(
    message_id: str,
    thread_id: str,
    *,
    sender: str,
    to: str,
    subject: str,
    body: str,
    epoch_ms: int,
    labels: list[str],
    html: bool = False,
    attachment: str | None = None,
) -> dict[str, Any]:
    """A Gmail message in the API's `format=full` shape."""
    text_part = {
        "mimeType": "text/html" if html else "text/plain",
        "headers": [{"name": "Content-Type", "value": "text/plain; charset=UTF-8"}],
        "body": {"data": b64(body)},
    }
    parts = [text_part]
    if attachment:
        parts.append(
            {"mimeType": "application/pdf", "filename": attachment, "body": {"attachmentId": "a1"}}
        )
    return {
        "id": message_id,
        "threadId": thread_id,
        "labelIds": labels,
        "internalDate": str(epoch_ms),
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": sender},
                {"name": "To", "value": to},
                {"name": "Subject", "value": subject},
            ],
            "parts": parts,
        },
    }
