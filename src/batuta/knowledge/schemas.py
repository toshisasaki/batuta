from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

LifecycleState = Literal["ACTIVE", "SUSPECT", "QUARANTINED", "PRUNED"]
EntryCategory = Literal["INVARIANT", "GOTCHA", "FAILURE_LESSON", "COMPONENT_BOUNDARY"]
AnnotationPhase = Literal[
    "SCAN",
    "TRIAGE",
    "HYDRATE",
    "DEBATE",
    "IMPLEMENT",
    "VERIFY",
    "CODE_REVIEW",
    "POST_MERGE",
    "HITL",
]

_CATEGORY_ALIASES: dict[str, EntryCategory] = {
    "CONVENTION": "INVARIANT",
    "ARCHITECTURAL_PATTERN": "INVARIANT",
    "ARCHITECTURE": "INVARIANT",
    "TRAP": "GOTCHA",
    "BOUNDARY": "COMPONENT_BOUNDARY",
    "MODULE_BOUNDARY": "COMPONENT_BOUNDARY",
}


class KnowledgeEntry(BaseModel):
    entry_id: str
    category: EntryCategory
    target_files: list[str]
    git_blob_sha: str | None = None
    ast_symbol_hash: str | None = None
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

    @model_validator(mode="before")
    @classmethod
    def _normalize_blueprint_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        raw_cat = str(out.get("category", "")).upper()
        if raw_cat in _CATEGORY_ALIASES:
            out["category"] = _CATEGORY_ALIASES[raw_cat]
        if "target_files" not in out and "target_paths" in out:
            out["target_files"] = out.pop("target_paths")
        if "summary" not in out and "observation" in out:
            out["summary"] = out.pop("observation")
        if "evidence" not in out and "recommended_rule" in out:
            out["evidence"] = out.pop("recommended_rule")
        if "confidence_score" not in out and "confidence" in out:
            out["confidence_score"] = out.pop("confidence")
        return out


class SessionAnnotation(BaseModel):
    phase: AnnotationPhase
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
