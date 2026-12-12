from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from batuta.deliberation.prompts import (
    LEAD_ARCHITECT_SYSTEM_PROMPT,
    QA_DIFF_REVIEW_SYSTEM_PROMPT,
    QA_STRATEGIST_SYSTEM_PROMPT,
    SECURITY_AUDITOR_SYSTEM_PROMPT,
    build_architect_turn_prompt,
    build_qa_diff_review_prompt,
    build_qa_turn_prompt,
    build_security_design_turn_prompt,
    build_security_diff_review_prompt,
)
from batuta.deliberation.schemas import (
    AuditVerdict,
    ImplementationSpec,
    QADiffReviewVerdict,
    TestPlan,
)
from batuta.gateway.model_registry import ModelRegistry
from batuta.gateway.structured_json import (
    extract_json_object,
    extract_message_content,
    invoke_structured_json,
)

__all__ = [
    "LeadArchitectAgent",
    "QATestStrategistAgent",
    "SecurityStandardsAuditorAgent",
    "extract_json_object",
    "extract_message_content",
    "invoke_structured_json",
]

_TModel = TypeVar("_TModel", bound=BaseModel)


def _invoke_structured(
    registry: ModelRegistry,
    requested_rank: int,
    agent_name: str,
    messages: list[dict[str, Any]],
    schema_cls: type[_TModel],
    extra_fields: dict[str, Any] | None = None,
    default_fields: dict[str, Any] | None = None,
    temperature: float = 0.1,
    workspace_path: str | Path | None = None,
) -> _TModel:
    return invoke_structured_json(
        registry,
        requested_rank=requested_rank,
        agent_name=agent_name,
        messages=messages,
        schema_cls=schema_cls,
        extra_fields=extra_fields,
        default_fields=default_fields,
        temperature=temperature,
        workspace_path=workspace_path,
    )


class LeadArchitectAgent:
    """Top-rank Lead Architect persona operating in Batuta's Deliberation Plane."""

    agent_name: str = "lead_architect"

    def __init__(self, model_registry: ModelRegistry, requested_rank: int | None = None) -> None:
        self.model_registry = model_registry
        self.requested_rank = requested_rank or model_registry.max_rank

    def propose_or_revise_spec(
        self,
        *,
        ticket_id: str,
        title: str,
        description: str,
        target_files: list[str],
        repo_context: str,
        round_number: int = 1,
        prior_spec: ImplementationSpec | None = None,
        qa_feedback: TestPlan | None = None,
        security_feedback: AuditVerdict | None = None,
        human_revision_notes: str | None = None,
        workspace_path: str | Path | None = None,
    ) -> ImplementationSpec:
        user_prompt = build_architect_turn_prompt(
            ticket_id=ticket_id,
            title=title,
            description=description,
            target_files=target_files,
            repo_context=repo_context,
            round_number=round_number,
            prior_spec=prior_spec,
            qa_feedback=qa_feedback,
            security_feedback=security_feedback,
            human_revision_notes=human_revision_notes,
        )
        return _invoke_structured(
            registry=self.model_registry,
            requested_rank=self.requested_rank,
            agent_name=self.agent_name,
            messages=[
                {"role": "system", "content": LEAD_ARCHITECT_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            schema_cls=ImplementationSpec,
            extra_fields={"ticket_id": ticket_id},
            default_fields={"spec_id": f"SPEC-{ticket_id}-R{round_number}"},
            workspace_path=workspace_path,
        )


class QATestStrategistAgent:
    """Top-rank QA & Test Strategist persona for deliberation and post-implementation diff review."""

    agent_name: str = "qa_strategist"

    def __init__(self, model_registry: ModelRegistry, requested_rank: int | None = None) -> None:
        self.model_registry = model_registry
        self.requested_rank = requested_rank or model_registry.max_rank

    def review_spec_and_plan_tests(
        self,
        *,
        ticket_id: str,
        title: str,
        description: str,
        repo_context: str,
        spec: ImplementationSpec,
        round_number: int = 1,
        prior_test_plan: TestPlan | None = None,
        workspace_path: str | Path | None = None,
    ) -> TestPlan:
        user_prompt = build_qa_turn_prompt(
            ticket_id=ticket_id,
            title=title,
            description=description,
            repo_context=repo_context,
            spec=spec,
            round_number=round_number,
            prior_test_plan=prior_test_plan,
        )
        return _invoke_structured(
            registry=self.model_registry,
            requested_rank=self.requested_rank,
            agent_name=self.agent_name,
            messages=[
                {"role": "system", "content": QA_STRATEGIST_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            schema_cls=TestPlan,
            extra_fields={"ticket_id": ticket_id},
            default_fields={"plan_id": f"PLAN-{ticket_id}-R{round_number}"},
            workspace_path=workspace_path,
        )

    def review_post_implementation_diff(
        self,
        *,
        ticket_id: str,
        spec: ImplementationSpec,
        test_plan: TestPlan,
        git_diff: str,
        verification_report: dict[str, Any],
        hydrated_context: dict[str, Any] | None = None,
        workspace_path: str | Path | None = None,
    ) -> QADiffReviewVerdict:
        user_prompt = build_qa_diff_review_prompt(
            ticket_id=ticket_id,
            spec=spec,
            test_plan=test_plan,
            git_diff=git_diff,
            verification_report=verification_report,
            hydrated_context=hydrated_context,
        )
        return _invoke_structured(
            registry=self.model_registry,
            requested_rank=self.requested_rank,
            agent_name=self.agent_name,
            messages=[
                {"role": "system", "content": QA_DIFF_REVIEW_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            schema_cls=QADiffReviewVerdict,
            extra_fields={"ticket_id": ticket_id},
            workspace_path=workspace_path,
        )


class SecurityStandardsAuditorAgent:
    """Top-rank Security & Standards Auditor with binding veto authority."""

    agent_name: str = "security_auditor"

    def __init__(self, model_registry: ModelRegistry, requested_rank: int | None = None) -> None:
        self.model_registry = model_registry
        self.requested_rank = requested_rank or model_registry.max_rank

    def audit_design(
        self,
        *,
        ticket_id: str,
        title: str,
        description: str,
        repo_context: str,
        spec: ImplementationSpec,
        test_plan: TestPlan,
        round_number: int = 1,
        prior_audit_verdict: AuditVerdict | None = None,
        workspace_path: str | Path | None = None,
    ) -> AuditVerdict:
        user_prompt = build_security_design_turn_prompt(
            ticket_id=ticket_id,
            title=title,
            description=description,
            repo_context=repo_context,
            spec=spec,
            test_plan=test_plan,
            round_number=round_number,
            prior_audit_verdict=prior_audit_verdict,
        )
        return _invoke_structured(
            registry=self.model_registry,
            requested_rank=self.requested_rank,
            agent_name=self.agent_name,
            messages=[
                {"role": "system", "content": SECURITY_AUDITOR_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            schema_cls=AuditVerdict,
            extra_fields={"ticket_id": ticket_id, "phase": "PRE_IMPLEMENTATION_DESIGN"},
            default_fields={"audit_id": f"AUD-DES-{ticket_id}-R{round_number}"},
            workspace_path=workspace_path,
        )

    def audit_diff(
        self,
        *,
        ticket_id: str,
        spec: ImplementationSpec,
        test_plan: TestPlan,
        git_diff: str,
        verification_report: dict[str, Any],
        hydrated_context: dict[str, Any] | None = None,
        workspace_path: str | Path | None = None,
    ) -> AuditVerdict:
        user_prompt = build_security_diff_review_prompt(
            ticket_id=ticket_id,
            spec=spec,
            test_plan=test_plan,
            git_diff=git_diff,
            verification_report=verification_report,
            hydrated_context=hydrated_context,
        )
        return _invoke_structured(
            registry=self.model_registry,
            requested_rank=self.requested_rank,
            agent_name=self.agent_name,
            messages=[
                {"role": "system", "content": SECURITY_AUDITOR_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            schema_cls=AuditVerdict,
            extra_fields={"ticket_id": ticket_id, "phase": "POST_IMPLEMENTATION_DIFF"},
            default_fields={"audit_id": f"AUD-DIFF-{ticket_id}"},
            workspace_path=workspace_path,
        )
