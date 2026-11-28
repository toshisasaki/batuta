from typing import Literal, NotRequired, TypedDict

from pydantic import BaseModel, Field


class TaskInput(BaseModel):
    ticket_id: str
    repo_url: str
    base_branch: str = "main"
    title: str
    description: str
    target_files: list[str] = Field(default_factory=list)
    test_commands: list[str] = Field(default_factory=list)
    lint_commands: list[str] = Field(default_factory=list)
    build_commands: list[str] = Field(default_factory=list)
    integration_test_commands: list[str] = Field(default_factory=list)
    initial_rank: int = 1
    max_attempts: int = 3


def _default_available_actions() -> list[Literal["APPROVE", "REVISE", "ABORT"]]:
    return ["APPROVE", "REVISE", "ABORT"]


class InterruptReviewPayload(BaseModel):
    thread_id: str
    ticket_id: str
    trigger_reason: str
    risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    architectural_summary: str
    security_verdict_summary: str
    diff_stat_summary: str
    available_actions: list[Literal["APPROVE", "REVISE", "ABORT"]] = Field(
        default_factory=_default_available_actions
    )


class HumanApprovalDecision(BaseModel):
    thread_id: str
    decision: Literal["APPROVE", "REVISE", "ABORT"]
    reviewer_identity: str
    revision_instructions: str | None = None


HitlStage = Literal[
    "TRIAGE_GOVERNANCE",
    "DEBATE_DEADLOCK",
    "BREAKING_CHANGE",
    "VERIFICATION",
    "PEER_REVIEW",
    "POST_PATCH_POLICY",
    "CIRCUIT_BREAKER",
    "PREEMPTED",
]


class BatutaWorkflowState(TypedDict):
    task: dict
    thread_id: str
    sandbox_id: str | None
    branch_name: str
    current_rank: int
    attempt_number: int
    hydrated_context: dict | None
    patch_result: dict | None
    verification_report: dict | None
    failure_diagnostics: list[str]
    session_annotations: list[dict]
    retrospective_report: dict | None
    status: Literal[
        "INGESTED",
        "CONTEXT_HYDRATED",
        "DEBATING",
        "SPEC_APPROVED",
        "SANDBOX_READY",
        "IMPLEMENTING",
        "VERIFYING",
        "CODE_REVIEW",
        "PEER_APPROVED",
        "PR_CREATED",
        "PAUSED_PREEMPTED",
        "CIRCUIT_BREAKER_TRIPPED",
        "ESCALATED_HITL",
        "RETROSPECTIVE_COMPLETE",
        "FAILED",
    ]
    pr_url: str | None
    workspace_path: NotRequired[str | None]
    escalated_from_rank: NotRequired[int | None]
    hitl_decision: NotRequired[dict | None]
    deliberation_result: NotRequired[dict | None]
    implementation_spec: NotRequired[dict | None]
    test_plan: NotRequired[dict | None]
    design_audit_verdict: NotRequired[dict | None]
    peer_review_result: NotRequired[dict | None]
    peer_review_rejections: NotRequired[int]
    hitl_stage: NotRequired[HitlStage | None]
    human_debate_guidance: NotRequired[str | None]
    track: NotRequired[Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]]
    priority_score: NotRequired[int]
    requires_triage_hitl: NotRequired[bool]
    triage_approved: NotRequired[bool]
    preempted_at_node: NotRequired[str | None]
    policy_gate_approved: NotRequired[bool]
    circuit_breaker_error: NotRequired[str | None]
    attestation_records: NotRequired[list[dict]]
    latest_git_diff: NotRequired[str | None]
    pending_diff_sha256: NotRequired[str | None]
    workspace_ephemeral: NotRequired[bool]


__all__ = [
    "BatutaWorkflowState",
    "HitlStage",
    "HumanApprovalDecision",
    "InterruptReviewPayload",
    "TaskInput",
]
