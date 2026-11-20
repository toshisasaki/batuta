from typing import Literal

from pydantic import BaseModel, Field

LifecycleState = Literal["ACTIVE", "SUSPECT", "QUARANTINED", "PRUNED"]
EntryCategory = Literal["INVARIANT", "GOTCHA", "FAILURE_LESSON", "COMPONENT_BOUNDARY"]


class KnowledgeEntry(BaseModel):
    entry_id: str
    category: EntryCategory
    target_files: list[str]
    git_blob_sha: str | None = None
    content: str
    state: LifecycleState = "ACTIVE"
    verification_count: int = 0
    failure_count: int = 0
    unreferenced_runs: int = 0
    created_at_commit: str = "HEAD"
    last_validated_commit: str = "HEAD"
    quarantined_at: str | None = None


class CandidateInsight(BaseModel):
    category: EntryCategory
    target_files: list[str]
    summary: str
    evidence: str
    confidence_score: float = Field(ge=0.0, le=1.0, default=0.9)


class SessionAnnotation(BaseModel):
    phase: Literal["HYDRATE", "IMPLEMENT", "VERIFY", "HITL"]
    attempt: int
    target_files: list[str] = Field(default_factory=list)
    message: str
    suspect_entry_ids: list[str] = Field(default_factory=list)


class RetrospectiveAction(BaseModel):
    action_type: Literal["CREATE", "VALIDATE", "MARK_SUSPECT", "QUARANTINE", "PRUNE"]
    entry_id: str
    reasoning: str


class RetrospectiveReport(BaseModel):
    ticket_id: str
    candidate_insights: list[CandidateInsight] = Field(default_factory=list)
    actions_taken: list[RetrospectiveAction] = Field(default_factory=list)
    summary: str
