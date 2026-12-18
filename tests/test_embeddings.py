"""Tests for the Voyage embeddings client, with a pretend HTTP server (no network, no key used)."""

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from core.settings import Settings
from integrations.embeddings import EmbeddingBusy, EmbeddingError, VoyageEmbedder
from integrations.fake_embeddings import FakeEmbedder

FAKE_KEY = "test-key-not-real"


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql+psycopg://unused@localhost/unused",
        "embedding_api_key": SecretStr(FAKE_KEY),
        "embedding_model": "voyage-4",
        **overrides,
    }
    return Settings(_env_file=None, **values)


def voyage(handler: Any) -> VoyageEmbedder:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VoyageEmbedder(settings(), client)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(seconds: float) -> None:
        return None

    monkeypatch.setattr("integrations.embeddings.asyncio.sleep", instant)


def answer(texts: list[str], dimensions: int = 4) -> httpx.Response:
    # Out of order on purpose: the client must sort by "index".
    data = [
        {"object": "embedding", "embedding": [float(i)] * dimensions, "index": i}
        for i in reversed(range(len(texts)))
    ]
    return httpx.Response(200, json={"object": "list", "data": data, "usage": {"total_tokens": 9}})


async def test_sends_the_documented_request_and_keeps_order() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(json.loads(request.content)["input"])

    vectors = await voyage(handler).embed(["first", "second", "third"], "document")
    assert [vector[0] for vector in vectors] == [0.0, 1.0, 2.0]
    request = seen[0]
    assert str(request.url) == "https://ai.mongodb.com/v1/embeddings"
    assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
    assert json.loads(request.content) == {
        "input": ["first", "second", "third"],
        "model": "voyage-4",
        "input_type": "document",
        "output_dimension": 1024,
    }


async def test_model_name_includes_the_vector_size() -> None:
    assert voyage(lambda request: answer([])).model == "voyage-4/1024"


async def test_a_refused_key_is_not_retried_and_never_echoed() -> None:
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(401, json={"detail": "Invalid key"})

    with pytest.raises(EmbeddingError) as error:
        await voyage(handler).embed(["x"], "query")
    assert len(attempts) == 1
    assert "check EMBEDDING_API_KEY" in str(error.value)
    assert FAKE_KEY not in str(error.value)


async def test_network_errors_are_retried() -> None:
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ConnectTimeout("timed out")
        return answer(["x"])

    assert len(await voyage(handler).embed(["x"], "query")) == 1


def test_missing_key_or_model_is_a_clear_error() -> None:
    with pytest.raises(EmbeddingError, match="EMBEDDING_API_KEY is not set"):
        VoyageEmbedder(settings(embedding_api_key=None))
    with pytest.raises(EmbeddingError, match="EMBEDDING_MODEL is not set"):
        VoyageEmbedder(settings(embedding_model=""))


async def test_fake_embedder_puts_shared_words_close_together() -> None:
    fake = FakeEmbedder(dimensions=64)
    a, b, c = await fake.embed(
        ["no meetings before 10", "meetings before 10 am", "vegetarian"], "query"
    )

    def cosine(x: list[float], y: list[float]) -> float:
        return sum(p * q for p, q in zip(x, y, strict=True))

    assert cosine(a, b) > 0.5 > cosine(a, c)


async def test_too_many_requests_is_not_retried_and_stops_sending() -> None:
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(429, json={"detail": "Rate limit"})

    embedder = voyage(handler)
    with pytest.raises(EmbeddingBusy):
        await embedder.embed(["x"], "query")
    assert len(attempts) == 1
    assert embedder.free_requests() == 0  # nothing more is sent this minute
    with pytest.raises(EmbeddingBusy):
        await embedder.embed(["y"], "query")
    assert len(attempts) == 1


async def test_never_more_than_three_requests_a_minute() -> None:
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return answer(json.loads(request.content)["input"])

    embedder = voyage(handler)
    for _ in range(3):
        await embedder.embed(["x"], "query")
    with pytest.raises(EmbeddingBusy):  # at once, without waiting
        await embedder.embed(["x"], "query")
    assert len(attempts) == 3


async def test_a_server_error_is_retried_once_then_reported() -> None:
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(503)

    with pytest.raises(EmbeddingError, match="unreachable"):
        await voyage(handler).embed(["x"], "query")
    assert len(attempts) == 2
