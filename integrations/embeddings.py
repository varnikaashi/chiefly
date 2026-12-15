"""Embeddings: turning text into a list of numbers so memories can be found by meaning.

"Meetings with my guide" and "Prof. Mehta prefers meetings before noon" share
almost no words, but their embeddings are close together, so `recall` finds one
from the other. This works in English and Hinglish alike.

Two implementations of the same interface, chosen by EMBEDDING_PROVIDER:
- VoyageEmbedder (here): the Voyage AI API, model from EMBEDDING_MODEL (voyage-4).
- FakeEmbedder (fake_embeddings.py): offline, for tests and AgentCI.

The text sent for embedding is never logged.
"""

import asyncio
from typing import Literal, Protocol

import httpx

from core.settings import Settings, get_settings

# "document" for text being stored, "query" for a question searching it. Voyage
# embeds the two a little differently, which makes search more accurate.
EmbeddingKind = Literal["document", "query"]

# Voyage accepts up to 1,000 texts per request.
BATCH_SIZE = 1000
RETRY_WAITS_SECONDS = (2.0, 8.0)  # after the 1st and 2nd failed attempt
# "Too many requests" (429): limits are per minute (only 3 a minute on the free tier),
# so a few seconds is not enough.
RATE_LIMIT_WAITS_SECONDS = (10.0, 25.0)
RETRY_AFTER_MAX_SECONDS = 25.0


class EmbeddingError(RuntimeError):
    """Embedding failed. The message is a plain sentence safe to show the model."""


class Embedder(Protocol):
    @property
    def model(self) -> str:
        """Names the model and vector size, e.g. 'voyage-4/1024'.

        Stored next to each embedding: vectors from different models can't be
        compared, so a change of model means re-embedding (done automatically).
        """
        ...

    async def embed(self, texts: list[str], kind: EmbeddingKind) -> list[list[float]]:
        """One vector per text, in the same order. Raises EmbeddingError."""
        ...


class VoyageEmbedder:
    """The Voyage AI embeddings API (directly, or through MongoDB Atlas)."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        if settings.embedding_api_key is None or not settings.embedding_api_key.get_secret_value():
            raise EmbeddingError("EMBEDDING_API_KEY is not set in .env.")
        if not settings.embedding_model:
            raise EmbeddingError("EMBEDDING_MODEL is not set in .env (for example voyage-4).")
        self._key = settings.embedding_api_key
        self._name = settings.embedding_model
        self._dimensions = settings.embedding_dimensions
        self._url = settings.embedding_url
        self._client = client or httpx.AsyncClient(timeout=settings.embedding_timeout_seconds)

    @property
    def model(self) -> str:
        return f"{self._name}/{self._dimensions}"

    async def embed(self, texts: list[str], kind: EmbeddingKind) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            vectors += await self._embed_batch(texts[start : start + BATCH_SIZE], kind)
        return vectors

    async def _embed_batch(self, texts: list[str], kind: EmbeddingKind) -> list[list[float]]:
        if not texts:
            return []
        body = {
            "input": texts,
            "model": self._name,
            "input_type": kind,
            "output_dimension": self._dimensions,
        }
        headers = {"Authorization": f"Bearer {self._key.get_secret_value()}"}
        for attempt in range(len(RETRY_WAITS_SECONDS) + 1):
            try:
                response = await self._client.post(self._url, json=body, headers=headers)
            except httpx.TransportError:
                response = None  # timeout or no connection: worth retrying
            if response is not None and response.status_code == 200:
                return _vectors(response.json(), len(texts))
            if response is not None and response.status_code in (400, 401, 403):
                raise EmbeddingError(_not_retryable(response.status_code))
            if attempt == len(RETRY_WAITS_SECONDS):
                break
            await asyncio.sleep(_wait(response, attempt))
        raise EmbeddingError(
            "The embedding service is busy or unreachable right now. Try again in a minute."
        )


def _wait(response: httpx.Response | None, attempt: int) -> float:
    """How long to wait before retrying: the service's Retry-After if it gave one."""
    if response is not None:
        try:
            return min(float(response.headers.get("retry-after", "")), RETRY_AFTER_MAX_SECONDS)
        except ValueError:
            pass
        if response.status_code == 429:
            return RATE_LIMIT_WAITS_SECONDS[attempt]
    return RETRY_WAITS_SECONDS[attempt]


def _not_retryable(status: int) -> str:
    if status == 400:
        return "The embedding service rejected the request (check EMBEDDING_MODEL in .env)."
    return "The embedding service refused the key (check EMBEDDING_API_KEY in .env)."


def _vectors(payload: dict[str, object], expected: int) -> list[list[float]]:
    data = payload.get("data")
    if not isinstance(data, list) or len(data) != expected:
        raise EmbeddingError("The embedding service sent back an unexpected answer.")
    ordered = sorted(data, key=lambda item: int(item["index"]))
    return [[float(number) for number in item["embedding"]] for item in ordered]


def get_embedder() -> Embedder:
    """The embedder chosen by EMBEDDING_PROVIDER. Raises EmbeddingError if not set up."""
    settings = get_settings()
    if settings.embedding_provider == "fake":
        from integrations.fake_embeddings import FakeEmbedder

        return FakeEmbedder(settings.embedding_dimensions)
    return VoyageEmbedder(settings)
