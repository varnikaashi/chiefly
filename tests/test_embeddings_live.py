"""Live check: real Voyage embeddings find the seeded memories by MEANING.

Skipped in normal test runs (it needs the internet and EMBEDDING_API_KEY). Run it with:

    uv run pytest -m live

It makes exactly 2 requests (one for the memories, one for the questions), so it
fits even the free tier's 3 requests a minute. The questions share few or no
words with the memory they should find, and some are in Hinglish.
It also checks that RECALL_MIN_SIMILARITY separates relevant from unrelated.
"""

import pytest

from core.settings import get_settings
from db.seed import MEMORIES
from integrations.embeddings import VoyageEmbedder

pytestmark = pytest.mark.live

# (question, the start of the memory recall must return); None means nothing should
# pass the relevance cut-off. Short, vague questions ("meetings with my guide") score
# lower than full ones, so the right memory is not always first, but it is returned.
QUESTIONS: list[tuple[str, str | None]] = [
    ("meetings with my guide", "Prof. Rajesh Mehta is my thesis guide"),
    ("subah kitne baje se meeting rakh sakte hain?", "No meetings before 10 am"),
    ("how long should my emails be?", "Keep email replies short"),
    ("Sneha ko kis language mein likhun?", "Write to Sneha and family in Hinglish"),
    ("who is doing the lit review?", "Ananya is writing the literature-review report"),
    ("food for the team dinner", "I am vegetarian"),
    ("what is the capital of France?", None),
]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))  # Voyage vectors have length 1


async def test_voyage_finds_memories_by_meaning() -> None:
    settings = get_settings()
    if settings.embedding_api_key is None or not settings.embedding_model:
        pytest.skip("EMBEDDING_API_KEY and EMBEDDING_MODEL are not set in .env")
    embedder = VoyageEmbedder(settings)
    texts = [text for _kind, text in MEMORIES]
    memories = await embedder.embed(texts, "document")
    questions = await embedder.embed([question for question, _ in QUESTIONS], "query")
    assert len(memories[0]) == settings.embedding_dimensions

    for (question, expected), vector in zip(QUESTIONS, questions, strict=True):
        scores = sorted(
            ((cosine(vector, memory), text) for memory, text in zip(memories, texts, strict=True)),
            reverse=True,
        )
        # Exactly what recall would return: the best 5 that pass the cut-off.
        recalled = [
            (score, text) for score, text in scores if score >= settings.recall_min_similarity
        ][: settings.recall_results_max]
        print(f"\n{question!r}")
        for score, text in recalled:
            print(f"   {score:.2f}  {text}")
        if expected is None:
            assert recalled == [], question
        else:
            assert any(text.startswith(expected) for _, text in recalled), question
