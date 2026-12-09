import hashlib
import logging
import math
import os
import re
from collections.abc import Sequence
from typing import Any, Protocol

logger = logging.getLogger(__name__)


def _get_litellm() -> Any:
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    return litellm


_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "fix",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "when",
        "with",
    }
)
_CAMEL_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")


class TextEmbedder(Protocol):
    def embed(self, text: str, file_paths: list[str] | None = None) -> list[float]: ...


def embedder_signature(embedder: Any) -> str:
    """Returns a stable cache/compatibility key encoding embedder class, model, and dimensions."""
    cls_name = type(embedder).__name__
    model = getattr(embedder, "model", "")
    dims = getattr(embedder, "dimensions", None)
    if dims is None:
        fallback = getattr(embedder, "_fallback", None)
        dims = getattr(fallback, "dimensions", "")
    return f"{cls_name}:{model}:{dims}"


def batch_embed(
    embedder: Any,
    items: Sequence[tuple[str, list[str] | None]],
) -> list[list[float]]:
    """Calls embedder.embed_many when supported, falling back to per-item embed()."""
    if not items:
        return []
    embed_many = getattr(embedder, "embed_many", None)
    if callable(embed_many):
        return list(embed_many(items))
    return [embedder.embed(text, file_paths=paths) for text, paths in items]


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Computes normalized dot product clamped to [0.0, 1.0]."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    sim = dot / (norm_a * norm_b)
    return max(0.0, min(1.0, sim))


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in re.findall(r"[A-Za-z0-9_./-]+", text):
        for piece in re.split(r"[/_.\-]+", raw):
            if not piece:
                continue
            sub = _CAMEL_RE.findall(piece)
            for tok in sub if sub else [piece]:
                low = tok.lower()
                if len(low) >= 2 and low not in _STOPWORDS:
                    tokens.append(low)
    return tokens


class DeterministicHashEmbedder:
    """Fast, offline, deterministic feature-hashing embedder for backlog deduplication."""

    def __init__(self, dimensions: int = 256) -> None:
        self.dimensions = dimensions

    def _add_feature(self, vec: list[float], feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=4).digest()
        val = int.from_bytes(digest, "little")
        bucket = val % self.dimensions
        sign = 1.0 if ((val >> 16) & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    def embed(self, text: str, file_paths: list[str] | None = None) -> list[float]:
        vec = [0.0] * self.dimensions
        tokens = _tokenize(text)
        for tok in tokens:
            self._add_feature(vec, f"w:{tok}", 1.0)
        for idx in range(len(tokens) - 1):
            self._add_feature(vec, f"bg:{tokens[idx]}_{tokens[idx + 1]}", 0.75)

        if file_paths:
            for fp in file_paths:
                norm_path = fp.strip().replace("\\", "/").lower()
                if not norm_path:
                    continue
                self._add_feature(vec, f"path:{norm_path}", 2.0)
                for tok in _tokenize(norm_path):
                    self._add_feature(vec, f"ptok:{tok}", 1.5)

        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0.0:
            return vec
        return [v / norm for v in vec]

    def embed_many(self, items: Sequence[tuple[str, list[str] | None]]) -> list[list[float]]:
        return [self.embed(text, file_paths=paths) for text, paths in items]


class LiteLLMEmbedder:
    """Optional LiteLLM embedding client with automatic fallback to DeterministicHashEmbedder."""

    def __init__(
        self,
        model: str = "text-embedding-3-small",
        dimensions: int = 256,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.model = model
        self.dimensions = dimensions
        self.timeout_seconds = timeout_seconds
        self._fallback = DeterministicHashEmbedder(dimensions=dimensions)

    def embed_many(self, items: Sequence[tuple[str, list[str] | None]]) -> list[list[float]]:
        if not items:
            return []
        combined_inputs = [
            f"{text}\n{' '.join(file_paths or [])}".strip() for text, file_paths in items
        ]
        try:
            litellm = _get_litellm()
            kwargs: dict[str, Any] = {
                "model": self.model,
                "input": combined_inputs,
                "timeout": self.timeout_seconds,
            }
            if self.dimensions > 0:
                kwargs["dimensions"] = self.dimensions
            try:
                resp = litellm.embedding(**kwargs)
            except TypeError:
                kwargs.pop("dimensions", None)
                kwargs.pop("timeout", None)
                resp = litellm.embedding(**kwargs)
            data = resp.get("data") if isinstance(resp, dict) else getattr(resp, "data", None)
            if data and len(data) == len(items):
                vectors: list[list[float]] = []
                for entry in data:
                    emb = (
                        entry.get("embedding")
                        if isinstance(entry, dict)
                        else getattr(entry, "embedding", None)
                    )
                    if not isinstance(emb, list) or not emb:
                        raise ValueError("Empty embedding vector in LiteLLM batch response")
                    vectors.append([float(x) for x in emb])
                return vectors
        except Exception as exc:
            logger.warning(
                "LiteLLM batch embedding failed for model %s (%d items); "
                "falling back to %d-dim hash embedder: %s",
                self.model,
                len(items),
                self._fallback.dimensions,
                exc,
            )
        return self._fallback.embed_many(items)

    def embed(self, text: str, file_paths: list[str] | None = None) -> list[float]:
        return self.embed_many([(text, file_paths)])[0]
