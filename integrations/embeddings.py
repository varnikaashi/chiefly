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

from core.ratelimit import MinuteLimiter
from core.settings import Settings, get_settings

# "document" for text being stored, "query" for a question searching it. Voyage
# embeds the two a little differently, which makes search more accurate.
EmbeddingKind = Literal["document", "query"]

# Voyage accepts up to 1,000 texts per request.
BATCH_SIZE = 1000
# One retry, only for a server error or a dropped connection.
RETRY_WAIT_SECONDS = 2.0


class EmbeddingError(RuntimeError):
    """Embedding failed. The message is a plain sentence safe to show the model."""


class EmbeddingBusy(EmbeddingError):
    """The per-minute request limit is used up (ours or Voyage's). Nothing was sent."""


class Embedder(Protocol):
    @property
    def model(self) -> str:
        """Names the model and vector size, e.g. 'voyage-4/1024'.

        Stored next to each embedding: vectors from different models can't be
        compared, so a change of model means re-embedding (done automatically).
        """
        ...

    def free_requests(self) -> int:
        """How many requests could be sent right now without passing the limit."""
        ...

    async def embed(self, texts: list[str], kind: EmbeddingKind) -> list[list[float]]:
        """One vector per text, in the same order. Raises EmbeddingError (or EmbeddingBusy)."""
        ...


class VoyageEmbedder:
    """The Voyage AI embeddings API (directly, or through MongoDB Atlas).

    Never sends more than EMBEDDING_REQUESTS_PER_MINUTE requests (3 on the free
    tier). When they are used up it raises EmbeddingBusy at once instead of
    waiting, so the owner never waits on memory search; the caller carries on
    without it. A "too many requests" answer from Voyage is not retried either.
    """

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
        self._limiter = MinuteLimiter(settings.embedding_requests_per_minute)

    @property
    def model(self) -> str:
        return f"{self._name}/{self._dimensions}"

    def free_requests(self) -> int:
        return self._limiter.free_slots()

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
        for attempt in range(2):
            if not self._limiter.try_acquire():
                raise EmbeddingBusy(BUSY)
            try:
                response = await self._client.post(self._url, json=body, headers=headers)
            except httpx.TransportError:
                response = None  # timeout or no connection: worth one retry
            if response is not None and response.status_code == 200:
                return _vectors(response.json(), len(texts))
            if response is not None and response.status_code == 429:
                self._limiter.fill()  # Voyage says stop: send nothing more this minute
                raise EmbeddingBusy(BUSY)
            if response is not None and response.status_code in (400, 401, 403):
                raise EmbeddingError(_not_retryable(response.status_code))
            if attempt == 0:
                await asyncio.sleep(RETRY_WAIT_SECONDS)
        raise EmbeddingError("The embedding service is unreachable right now.")


BUSY = "The free limit of memory searches per minute is used up."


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
