import json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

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

_TModel = TypeVar("_TModel", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_OUTER_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extracts and parses the outermost JSON object from raw model output."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Model output did not contain valid JSON object")

    # 1. Try direct parse first so embedded markdown fences inside JSON strings are never hijacked
    try:
        direct = json.loads(text)
        if isinstance(direct, dict):
            return direct
    except json.JSONDecodeError:
        pass

    # 2. If the entire response is wrapped in an outer markdown fence, unwrap it first
    outer_match = _OUTER_FENCE_RE.match(text)
    if outer_match:
        inner = outer_match.group(1).strip()
        try:
            parsed_outer = json.loads(inner)
            if isinstance(parsed_outer, dict):
                return parsed_outer
        except json.JSONDecodeError:
            text = inner

    # 3. Try outermost {...} slice (handles leading/trailing prose around a JSON object containing fences)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end >= start:
        try:
            parsed_slice = json.loads(text[start : end + 1])
            if isinstance(parsed_slice, dict):
                return parsed_slice
        except json.JSONDecodeError:
            pass

    # 4. Fall back to non-greedy fenced JSON blocks
    for fence_match in _CODE_FENCE_RE.finditer(text):
        try:
            parsed_fence = json.loads(fence_match.group(1).strip())
            if isinstance(parsed_fence, dict):
                return parsed_fence
        except json.JSONDecodeError:
            continue

    raise ValueError("Model output did not contain valid JSON object")


def _extract_content(response: dict[str, Any]) -> str:
    choices = response.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    return str(msg.get("content") or "")


def _invoke_structured(
    registry: ModelRegistry,
    requested_rank: int,
    agent_name: str,
    messages: list[dict[str, Any]],
    schema_cls: type[_TModel],
    extra_fields: dict[str, Any] | None = None,
    default_fields: dict[str, Any] | None = None,
    temperature: float = 0.1,
) -> _TModel:
    """Invokes ModelRegistry and parses structured Pydantic output with 1 inline self-repair retry."""
    convo = list(messages)
    last_err: Exception | None = None

    for attempt in range(2):
        response, metadata = registry.chat_completion(
            requested_rank=requested_rank,
            messages=convo,
            agent_name=agent_name,
            temperature=temperature,
        )
        raw_content = _extract_content(response)
        try:
            parsed = extract_json_object(raw_content)
            if default_fields:
                for key, val in default_fields.items():
                    parsed.setdefault(key, val)
            if extra_fields:
                parsed.update(extra_fields)
            parsed["model_routing"] = metadata.model_dump()
            return schema_cls(**parsed)
        except (ValueError, ValidationError) as exc:
            last_err = exc
            if attempt == 0:
                convo.append({"role": "assistant", "content": raw_content})
                convo.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous response failed JSON/schema validation with error:\n"
                            f"{exc}\n\n"
                            "Return ONLY a single valid JSON object fixing every schema error."
                        ),
                    }
                )
                continue
            raise

    assert last_err is not None
    raise last_err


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
    ) -> AuditVerdict:
        user_prompt = build_security_design_turn_prompt(
            ticket_id=ticket_id,
            title=title,
            description=description,
            repo_context=repo_context,
            spec=spec,
            test_plan=test_plan,
            round_number=round_number,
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
        )
