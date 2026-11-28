from typing import TYPE_CHECKING, Any

from batuta.backlog.embeddings import (
    DeterministicHashEmbedder,
    LiteLLMEmbedder,
    TextEmbedder,
    cosine_similarity,
)
from batuta.backlog.store import BacklogStore, BacklogTicket, TicketQueueStatus

if TYPE_CHECKING:
    from batuta.backlog.github_sync import GitHubIssueSync, verify_github_signature
    from batuta.backlog.scheduler import DualTrackScheduler, PreemptionCoordinator


def __getattr__(name: str) -> Any:
    if name in ("GitHubIssueSync", "verify_github_signature"):
        from batuta.backlog import github_sync

        return getattr(github_sync, name)
    if name in ("DualTrackScheduler", "PreemptionCoordinator"):
        from batuta.backlog import scheduler

        return getattr(scheduler, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BacklogStore",
    "BacklogTicket",
    "DeterministicHashEmbedder",
    "DualTrackScheduler",
    "GitHubIssueSync",
    "LiteLLMEmbedder",
    "PreemptionCoordinator",
    "TextEmbedder",
    "TicketQueueStatus",
    "cosine_similarity",
    "verify_github_signature",
]
