import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from batuta.backlog.embeddings import (
    DeterministicHashEmbedder,
    TextEmbedder,
    batch_embed,
    cosine_similarity,
)
from batuta.triage.schemas import IncomingWorkItem

logger = logging.getLogger(__name__)

AMBIGUOUS_LOW: float = 0.72
DUPLICATE_HIGH: float = 0.88


def _norm_files(paths: Sequence[str]) -> set[str]:
    return {p.strip().replace("\\", "/").lstrip("./") for p in paths if p and p.strip()}


class _ComparableTicket(Protocol):
    ticket_id: str
    title: str
    description: str
    status: str
    target_files: list[str]
    embedding: list[float]


@dataclass
class DeduplicationMatch:
    is_duplicate: bool
    duplicate_of_id: str | None
    similarity_score: float
    ambiguous_band: bool  # True when 0.72 <= similarity_score < 0.88


class BacklogDeduplicator:
    """Fingerprint + semantic cosine-similarity deduplicator with 0.72..0.88 ambiguous band."""

    def __init__(self, embedder: TextEmbedder | None = None) -> None:
        self.embedder: TextEmbedder = embedder or DeterministicHashEmbedder()

    def _embed_item(self, title: str, description: str, target_files: list[str]) -> list[float]:
        text = f"{title}\n{description}"
        return self.embedder.embed(text, file_paths=target_files)

    def check_candidate(
        self,
        item: IncomingWorkItem,
        existing_tickets: Sequence[_ComparableTicket],
    ) -> tuple[list[float], DeduplicationMatch]:
        embedding = self._embed_item(item.title, item.description, item.target_files)
        norm_title = " ".join(item.title.lower().split())
        item_files = _norm_files(item.target_files)

        active_existing = [
            ex
            for ex in existing_tickets
            if ex.ticket_id != item.ticket_id and ex.status not in ("MERGED", "DUPLICATE", "FAILED")
        ]

        # Batch-embed any existing tickets missing stored embeddings in a single call
        missing = [ex for ex in active_existing if not ex.embedding]
        missing_vecs: dict[str, list[float]] = {}
        if missing:
            computed = batch_embed(
                self.embedder,
                [(f"{ex.title}\n{ex.description}", ex.target_files) for ex in missing],
            )
            for ex, vec in zip(missing, computed, strict=True):
                missing_vecs[ex.ticket_id] = vec

        fallback_hash: DeterministicHashEmbedder | None = None
        fallback_item_vec: list[float] | None = None
        best_id: str | None = None
        max_sim = 0.0

        for existing in active_existing:
            existing_title = " ".join(existing.title.lower().split())
            if norm_title == existing_title and item_files == _norm_files(existing.target_files):
                return embedding, DeduplicationMatch(
                    is_duplicate=True,
                    duplicate_of_id=existing.ticket_id,
                    similarity_score=1.0,
                    ambiguous_band=False,
                )

            other_emb = existing.embedding or missing_vecs[existing.ticket_id]
            if len(embedding) != len(other_emb):
                # Dimension mismatch (e.g. LiteLLM fallback vs stored vector): score in shared hash space
                if fallback_hash is None:
                    fallback_hash = DeterministicHashEmbedder()
                    fallback_item_vec = fallback_hash.embed(
                        f"{item.title}\n{item.description}", file_paths=item.target_files
                    )
                    logger.warning(
                        "Embedding dimension mismatch (%d vs %d) during dedup; "
                        "falling back to shared hash space.",
                        len(embedding),
                        len(other_emb),
                    )
                assert fallback_item_vec is not None
                other_hash = fallback_hash.embed(
                    f"{existing.title}\n{existing.description}", file_paths=existing.target_files
                )
                sim = cosine_similarity(fallback_item_vec, other_hash)
            else:
                sim = cosine_similarity(embedding, other_emb)
            if sim > max_sim:
                max_sim = sim
                best_id = existing.ticket_id

        if max_sim >= DUPLICATE_HIGH and best_id is not None:
            return embedding, DeduplicationMatch(
                is_duplicate=True,
                duplicate_of_id=best_id,
                similarity_score=max_sim,
                ambiguous_band=False,
            )

        if max_sim >= AMBIGUOUS_LOW and best_id is not None:
            return embedding, DeduplicationMatch(
                is_duplicate=False,
                duplicate_of_id=best_id,
                similarity_score=max_sim,
                ambiguous_band=True,
            )

        return embedding, DeduplicationMatch(
            is_duplicate=False,
            duplicate_of_id=None,
            similarity_score=max_sim,
            ambiguous_band=False,
        )
