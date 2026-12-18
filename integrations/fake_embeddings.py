"""FakeEmbedder: an offline stand-in for the embedding model, for tests and AgentCI.

It does not understand meaning. Each word is hashed to a few positions in the
vector, so texts sharing words come out close together and texts sharing none
come out far apart. That is enough to test the memory code (saving, ranking,
the relevance cut-off, other owners' memories never showing) without a network.
"""

import hashlib
import math
import re

from integrations.embeddings import EmbeddingKind

_WORD = re.compile(r"\w+", re.UNICODE)


class FakeEmbedder:
    def __init__(self, dimensions: int = 1024) -> None:
        self._dimensions = dimensions
        self.calls = 0  # how many times embed() ran (tests check batching)

    @property
    def model(self) -> str:
        return f"fake/{self._dimensions}"

    def free_requests(self) -> int:
        return 1_000_000  # no limit offline

    async def embed(self, texts: list[str], kind: EmbeddingKind) -> list[list[float]]:
        self.calls += 1
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self._dimensions
        for word in _WORD.findall(text.lower()):
            digest = hashlib.sha256(word.encode()).digest()
            for i in range(3):  # three positions per word, so collisions rarely matter
                vector[int.from_bytes(digest[i * 4 : i * 4 + 4], "big") % self._dimensions] += 1
        length = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / length for value in vector]
