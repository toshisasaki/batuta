from typing import Any, ClassVar, Literal

from pydantic import BaseModel, Field

from batuta.gateway.model_registry import ModelBindingMetadata
from batuta.knowledge.schemas import CandidateInsight

MAX_DEBATE_TURNS: int = 6

PersonaRole = Literal["LEAD_ARCHITECT", "QA_STRATEGIST", "SECURITY_AUDITOR"]


class FileModificationPlan(BaseModel):
    file_path: str
    action: Literal["CREATE", "MODIFY", "DELETE"]
    responsibilities: str
    public_interfaces_affected: list[str] = Field(default_factory=list)


class ImplementationSpec(BaseModel):
    model_routing: ModelBindingMetadata
    spec_id: str
    ticket_id: str
    architectural_summary: str
    design_patterns_applied: list[str] = Field(default_factory=list)
    file_plans: list[FileModificationPlan]
    step_by_step_instructions: list[str]
    modularity_and_complexity_notes: str
    breaking_change: bool = False
    implementer_min_rank: int = Field(
        default=2, ge=1, description="Minimum recommended capability rank for implementer"
    )
    consensus_status: Literal["DRAFT", "REVISED", "FINALIZED"]
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class TestCaseSpec(BaseModel):
    __test__: ClassVar[bool] = False
    test_name: str
    test_type: Literal["UNIT", "INTEGRATION", "REGRESSION", "SECURITY_NEGATIVE"]
    target_file: str
    given_preconditions: str
    when_action: str
    then_expected_outcome: str


class TestPlan(BaseModel):
    __test__: ClassVar[bool] = False
    model_routing: ModelBindingMetadata
    plan_id: str
    ticket_id: str
    acceptance_criteria: list[str]
    test_cases: list[TestCaseSpec]
    required_commands: list[str] = Field(default_factory=lambda: ["pytest -q"])
    minimum_coverage_expectations: str
    qa_sign_off: Literal["APPROVED", "NEEDS_SPEC_REVISION"]
    blocking_concerns: list[str] = Field(default_factory=list)
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class SecurityFinding(BaseModel):
    rule_id: str
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    location: str
    description: str
    remediation_requirement: str


class AuditVerdict(BaseModel):
    model_routing: ModelBindingMetadata
    audit_id: str
    ticket_id: str
    phase: Literal["PRE_IMPLEMENTATION_DESIGN", "POST_IMPLEMENTATION_DIFF"]
    verdict: Literal["APPROVED", "CHANGES_REQUIRED", "REJECTED_VETO"]
    findings: list[SecurityFinding] = Field(default_factory=list)
    standards_compliance_notes: str
    veto_reason: str = ""
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class QADiffReviewVerdict(BaseModel):
    model_routing: ModelBindingMetadata
    ticket_id: str
    qa_sign_off: Literal["APPROVED", "NEEDS_CODE_REVISION"]
    unmet_acceptance_criteria: list[str] = Field(default_factory=list)
    missing_or_weak_tests: list[str] = Field(default_factory=list)
    review_notes: str
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class DebateTurnRecord(BaseModel):
    turn_number: int = Field(ge=1, le=MAX_DEBATE_TURNS)
    round_number: int = Field(ge=1, le=2)
    speaker: PersonaRole
    summary: str
    output_payload: dict[str, Any]
    model_routing: ModelBindingMetadata


class DeliberationResult(BaseModel):
    ticket_id: str
    converged: bool
    turns_used: int = Field(ge=0, le=MAX_DEBATE_TURNS)
    transcript: list[DebateTurnRecord] = Field(default_factory=list)
    implementation_spec: ImplementationSpec | None = None
    test_plan: TestPlan | None = None
    audit_verdict: AuditVerdict | None = None
    requires_breaking_change_hitl: bool = False
    deadlock_reason: str | None = None
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class PeerReviewResult(BaseModel):
    ticket_id: str
    approved: bool
    vetoed: bool
    diff_validation_errors: list[str] = Field(default_factory=list)
    audit_verdict: AuditVerdict | None = None
    qa_verdict: QADiffReviewVerdict | None = None
    actionable_remediation: list[str] = Field(default_factory=list)
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


def is_unanimous_consensus(
    spec: ImplementationSpec | None,
    test_plan: TestPlan | None,
    audit_verdict: AuditVerdict | None,
) -> bool:
    """Hard three-way consensus predicate required to exit the Deliberation Plane."""
    if spec is None or test_plan is None or audit_verdict is None:
        return False
    return (
        spec.consensus_status == "FINALIZED"
        and test_plan.qa_sign_off == "APPROVED"
        and audit_verdict.phase == "PRE_IMPLEMENTATION_DESIGN"
        and audit_verdict.verdict == "APPROVED"
    )
