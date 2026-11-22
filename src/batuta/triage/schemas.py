from typing import Literal

from pydantic import BaseModel, Field

from batuta.gateway.model_registry import ModelBindingMetadata
from batuta.knowledge.schemas import CandidateInsight


class IncomingWorkItem(BaseModel):
    ticket_id: str
    source: Literal["HUMAN_CLI", "GITHUB_ISSUE", "AUTONOMOUS_SCANNER"]
    title: str
    description: str
    repo_url: str = "."
    base_branch: str = "main"
    target_files: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    finding_category: Literal["BUG", "SECURITY", "PERFORMANCE", "TECH_DEBT"] | None = None
    finding_severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"] | None = None
    github_issue_number: int | None = None


class TriageDecision(BaseModel):
    model_routing: ModelBindingMetadata
    ticket_id: str
    track: Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]
    priority_score: int = Field(ge=1, le=100, description="100 = highest urgency")
    preempt_active_track_b: bool
    is_duplicate: bool
    duplicate_of_id: str | None = None
    assigned_rank: int = Field(ge=1, description="Assigned capability rank from 1..N")
    requires_hitl_gate: bool
    routing_rationale: str = Field(max_length=300)
    target_modules: list[str]
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)
