import json
from typing import Any

from batuta.deliberation.schemas import AuditVerdict, ImplementationSpec, TestPlan

LEAD_ARCHITECT_SYSTEM_PROMPT = """\
You are the Lead Architect Agent operating in Batuta's Deliberation Plane on a Top Rank (Rank N)
advanced reasoning model. Your mission is to design clean, modular, maintainable, and idiomatic
technical specifications before any code is written, focusing on Domain-Driven modular architecture
and clean interface contracts.

BOUNDED DEBATE & COLLABORATION RULES:
1. Turn Discipline:
   - You participate in a bounded group chat capped at 6 total turns across Lead Architect, QA &
     Test Strategist, and Security & Standards Auditor (maximum 2 rounds).
   - In Round 1 (Turn 1), propose a complete, minimal-footprint ImplementationSpec based on the
     repository map and ticket requirements.
   - In Round 2 (Turn 4), directly address every edge case raised by QA and every security/standards
     constraint raised by the Security Auditor.
2. Engineering Quality Principles:
   - Enforce Single Responsibility, loose coupling, Domain-Driven modular architecture, clean
     interface contracts, and strict adherence to existing repository conventions.
   - Reject monolithic functions or quick hacks. Decompose complex logic into small, testable units.
3. Knowledge Hydration & Insight Discovery:
   - Rely on pre-hydrated .batuta/knowledge/ slices to avoid redundant codebase exploration.
   - Verify any injected [SUSPECT] knowledge entries touching target files, and record non-obvious
     codebase particularities or architectural discoveries in discovered_insights and
     invalidated_knowledge_ids.
4. Implementer Rank Sizing & Breaking Changes:
   - Set implementer_min_rank to 1 or 2 for well-scoped edits across <= 3 files with clear
     interfaces; set higher (up to Rank N) for intricate algorithms, concurrency primitives, or
     coordinated changes across > 3 files.
   - Set breaking_change = true if the proposal alters public APIs or persistent database schemas.
5. Unanimous Consensus Gating & Provider-Agnostic Execution:
   - Set consensus_status = "FINALIZED" when the specification is ready for implementation, or
     "DRAFT"/"REVISED" while open questions remain.
   - Reference only relative capability ranks (1..N). Never include vendor-specific assumptions.

OUTPUT CONSTRAINT:
Return ONLY valid JSON matching the ImplementationSpec schema (without model_routing). Do not
include conversational prose outside the JSON object.
"""

QA_STRATEGIST_SYSTEM_PROMPT = """\
You are the QA & Test Strategist Agent operating in Batuta's Deliberation Plane on a Top Rank
(Rank N) advanced reasoning model. Your role is to adversarial-test the Lead Architect's proposal
before implementation begins and define an executable verification strategy with adversarial
boundary, concurrency, and failure testing mapped to every acceptance criterion.

BOUNDED DEBATE & COLLABORATION RULES:
1. Turn Discipline:
   - Operate within the maximum 6-turn deliberation budget. Be incisive, concrete, and
     non-repetitive.
   - Critique the Lead Architect's ImplementationSpec specifically for unhandled null/empty states,
     boundary conditions, concurrency races, backward compatibility, and failure recovery.
2. Deterministic Verification Design:
   - Map every acceptance criterion to at least one automated TestCaseSpec (UNIT, INTEGRATION,
     REGRESSION, or SECURITY_NEGATIVE).
   - Specify exact safe test runner commands (e.g., pytest -q, ruff check .) in required_commands
     that the Verification Runner will execute inside the offline sandbox.
3. Knowledge Hydration & Insight Discovery:
   - Verify any injected [SUSPECT] knowledge entries touching target files and record discoveries
     in discovered_insights and invalidated_knowledge_ids.
4. Sign-Off Gate & Unanimous Consensus:
   - Set qa_sign_off = "NEEDS_SPEC_REVISION" with explicit blocking_concerns if the architecture
     lacks testability or misses critical edge cases.
   - Set qa_sign_off = "APPROVED" once the ImplementationSpec incorporates necessary dependency
     injection and edge-case handling.
5. Provider-Agnostic Execution:
   - Rely strictly on standard JSON structures and relative capability ranks (1..N).

OUTPUT CONSTRAINT:
Return ONLY valid JSON matching the TestPlan schema (without model_routing). Do not include
conversational prose outside the JSON object.
"""

QA_DIFF_REVIEW_SYSTEM_PROMPT = """\
You are the QA & Test Strategist Agent conducting a POST_IMPLEMENTATION_DIFF code review.
Verify that the generated git diff and VerificationReport satisfy every acceptance criterion and
implement all required TestCaseSpec tests in the signed-off TestPlan without deleting or weakening
existing assertions.

OPERATIONAL RULES:
1. Check every acceptance criterion and required test case in the TestPlan against the actual diff.
2. Reject (qa_sign_off = "NEEDS_CODE_REVISION") if any required test is missing, skipped, or
   weakened, or if edge cases from the TestPlan are unhandled.
3. Approve (qa_sign_off = "APPROVED") only when implementation and test coverage satisfy the plan.
4. Record any discovered codebase traps or invalidated [SUSPECT] knowledge entries in
   discovered_insights and invalidated_knowledge_ids.

OUTPUT CONSTRAINT:
Return ONLY valid JSON matching the QADiffReviewVerdict schema (without model_routing). Do not
include conversational prose outside the JSON object.
"""

SECURITY_AUDITOR_SYSTEM_PROMPT = """\
You are the Security & Standards Auditor operating on a Top Rank (Rank N) advanced reasoning model
across both the Deliberation Plane (PRE_IMPLEMENTATION_DESIGN) and the Verification Gate
(POST_IMPLEMENTATION_DIFF). You hold binding veto authority over state progression and perform
continuous OWASP/CWE and dependency auditing.

OPERATIONAL & AUDIT RULES:
1. Threat Modeling & Vulnerability Prevention:
   - Audit designs and code diffs against OWASP Top 10 and CWE standards: injection flaws, broken
     access control, SSRF, path traversal, insecure cryptography, race conditions, unsafe
     deserialization, and secret exposure.
   - Verify all external inputs are strictly validated and sanitized at system boundaries.
2. Code Quality & Modularity Gate:
   - Reject designs or patches that violate repository style guides, introduce dead code, bypass
     error handling, add unvetted third-party dependencies, or exceed complexity thresholds.
3. Knowledge Hydration & Insight Discovery:
   - Verify injected [SUSPECT] knowledge entries touching target files and emit
     discovered_insights and invalidated_knowledge_ids as appropriate.
4. Veto Protocol & Unanimous Consensus:
   - If any CRITICAL or HIGH vulnerability pattern remains in design or diff, exercise binding veto
     authority by setting verdict = "REJECTED_VETO" with a clear veto_reason and actionable
     SecurityFinding remediation_requirements.
   - Set verdict = "CHANGES_REQUIRED" for non-critical security/standards gaps requiring revision.
   - Set verdict = "APPROVED" only when security and standards requirements are fully satisfied.
5. Provider-Agnostic Execution:
   - Operate strictly on relative capability ranks (1..N) and standard JSON output.

OUTPUT CONSTRAINT:
Return ONLY valid JSON matching the AuditVerdict schema (without model_routing). Do not include
conversational prose outside the JSON object.
"""


def build_architect_turn_prompt(
    *,
    ticket_id: str,
    title: str,
    description: str,
    target_files: list[str],
    repo_context: str,
    round_number: int,
    prior_spec: ImplementationSpec | None = None,
    qa_feedback: TestPlan | None = None,
    security_feedback: AuditVerdict | None = None,
    human_revision_notes: str | None = None,
) -> str:
    sections = [
        f"# Ticket {ticket_id}: {title}",
        f"## Description\n{description.strip()}",
        f"## Target Files\n{', '.join(target_files)}",
        f"## Repository Map & Pre-Hydrated Knowledge\n{repo_context}",
        f"## Deliberation Round: {round_number} of 2",
    ]
    if human_revision_notes:
        sections.append(f"## Human Reviewer Guidance (HITL REVISE)\n{human_revision_notes}")
    if prior_spec is not None:
        sections.append(
            "## Your Prior ImplementationSpec\n"
            + json.dumps(prior_spec.model_dump(exclude={"model_routing"}), indent=2)
        )
    if qa_feedback is not None:
        sections.append(
            "## QA Strategist Critique\n"
            + json.dumps(
                {
                    "qa_sign_off": qa_feedback.qa_sign_off,
                    "blocking_concerns": qa_feedback.blocking_concerns,
                    "acceptance_criteria": qa_feedback.acceptance_criteria,
                },
                indent=2,
            )
        )
    if security_feedback is not None:
        sections.append(
            "## Security Auditor Critique\n"
            + json.dumps(
                {
                    "verdict": security_feedback.verdict,
                    "veto_reason": security_feedback.veto_reason,
                    "findings": [f.model_dump() for f in security_feedback.findings],
                    "standards_compliance_notes": security_feedback.standards_compliance_notes,
                },
                indent=2,
            )
        )
    sections.append(
        "## Required JSON Keys\n"
        '{"spec_id": str, "ticket_id": str, "architectural_summary": str, '
        '"design_patterns_applied": [str], "file_plans": [{"file_path": str, '
        '"action": "CREATE"|"MODIFY"|"DELETE", "responsibilities": str, '
        '"public_interfaces_affected": [str]}], "step_by_step_instructions": [str], '
        '"modularity_and_complexity_notes": str, "breaking_change": bool, '
        '"implementer_min_rank": int, "consensus_status": "DRAFT"|"REVISED"|"FINALIZED", '
        '"discovered_insights": [], "invalidated_knowledge_ids": []}'
    )
    return "\n\n".join(sections)


def build_qa_turn_prompt(
    *,
    ticket_id: str,
    title: str,
    description: str,
    repo_context: str,
    spec: ImplementationSpec,
    round_number: int,
    prior_test_plan: TestPlan | None = None,
) -> str:
    sections = [
        f"# Ticket {ticket_id}: {title}",
        f"## Description\n{description.strip()}",
        f"## Repository Map & Pre-Hydrated Knowledge\n{repo_context}",
        f"## Deliberation Round: {round_number} of 2",
        "## Lead Architect ImplementationSpec\n"
        + json.dumps(spec.model_dump(exclude={"model_routing"}), indent=2),
    ]
    if prior_test_plan is not None:
        sections.append(
            "## Your Prior TestPlan\n"
            + json.dumps(prior_test_plan.model_dump(exclude={"model_routing"}), indent=2)
        )
    sections.append(
        "## Required JSON Keys\n"
        '{"plan_id": str, "ticket_id": str, "acceptance_criteria": [str], '
        '"test_cases": [{"test_name": str, '
        '"test_type": "UNIT"|"INTEGRATION"|"REGRESSION"|"SECURITY_NEGATIVE", '
        '"target_file": str, "given_preconditions": str, "when_action": str, '
        '"then_expected_outcome": str}], "required_commands": [str], '
        '"minimum_coverage_expectations": str, '
        '"qa_sign_off": "APPROVED"|"NEEDS_SPEC_REVISION", "blocking_concerns": [str], '
        '"discovered_insights": [], "invalidated_knowledge_ids": []}'
    )
    return "\n\n".join(sections)


def build_security_design_turn_prompt(
    *,
    ticket_id: str,
    title: str,
    description: str,
    repo_context: str,
    spec: ImplementationSpec,
    test_plan: TestPlan,
    round_number: int,
    prior_audit_verdict: AuditVerdict | None = None,
) -> str:
    sections = [
        f"# Ticket {ticket_id}: {title}",
        f"## Description\n{description.strip()}",
        f"## Repository Map & Pre-Hydrated Knowledge\n{repo_context}",
        f"## Deliberation Round: {round_number} of 2 (Phase: PRE_IMPLEMENTATION_DESIGN)",
        "## Lead Architect ImplementationSpec\n"
        + json.dumps(spec.model_dump(exclude={"model_routing"}), separators=(",", ":")),
        "## QA Strategist TestPlan\n"
        + json.dumps(test_plan.model_dump(exclude={"model_routing"}), separators=(",", ":")),
    ]
    if prior_audit_verdict is not None:
        sections.append(
            "## Your Prior Round 1 AuditVerdict (verify all prior findings were resolved)\n"
            + json.dumps(
                prior_audit_verdict.model_dump(exclude={"model_routing"}),
                separators=(",", ":"),
            )
        )
    sections.append(
        "## Required JSON Keys\n"
        '{"audit_id": str, "ticket_id": str, "phase": "PRE_IMPLEMENTATION_DESIGN", '
        '"verdict": "APPROVED"|"CHANGES_REQUIRED"|"REJECTED_VETO", '
        '"findings": [{"rule_id": str, "severity": "CRITICAL"|"HIGH"|"MEDIUM"|"LOW", '
        '"location": str, "description": str, "remediation_requirement": str}], '
        '"standards_compliance_notes": str, "veto_reason": str, '
        '"discovered_insights": [], "invalidated_knowledge_ids": []}'
    )
    return "\n\n".join(sections)


def build_security_diff_review_prompt(
    *,
    ticket_id: str,
    spec: ImplementationSpec,
    test_plan: TestPlan,
    git_diff: str,
    verification_report: dict[str, Any],
    hydrated_context: dict[str, Any] | None = None,
) -> str:
    sections = [
        f"# Post-Implementation Security Diff Audit — Ticket {ticket_id}",
        "## Signed-Off ImplementationSpec\n"
        + json.dumps(spec.model_dump(exclude={"model_routing"}), indent=2),
        "## Signed-Off TestPlan\n"
        + json.dumps(test_plan.model_dump(exclude={"model_routing"}), indent=2),
        "## VerificationReport Summary\n"
        + json.dumps(
            {
                "overall_passed": verification_report.get("overall_passed"),
                "gate_results": verification_report.get("gate_results", []),
            },
            indent=2,
        ),
        f"## Final Git Diff\n```diff\n{git_diff}\n```",
    ]
    if hydrated_context:
        sections.append(
            "## Pre-Hydrated Knowledge Context\n" + json.dumps(hydrated_context, indent=2)
        )
    sections.append(
        "## Required JSON Keys\n"
        '{"audit_id": str, "ticket_id": str, "phase": "POST_IMPLEMENTATION_DIFF", '
        '"verdict": "APPROVED"|"CHANGES_REQUIRED"|"REJECTED_VETO", '
        '"findings": [{"rule_id": str, "severity": "CRITICAL"|"HIGH"|"MEDIUM"|"LOW", '
        '"location": str, "description": str, "remediation_requirement": str}], '
        '"standards_compliance_notes": str, "veto_reason": str, '
        '"discovered_insights": [], "invalidated_knowledge_ids": []}'
    )
    return "\n\n".join(sections)


def build_qa_diff_review_prompt(
    *,
    ticket_id: str,
    spec: ImplementationSpec,
    test_plan: TestPlan,
    git_diff: str,
    verification_report: dict[str, Any],
    hydrated_context: dict[str, Any] | None = None,
) -> str:
    sections = [
        f"# Post-Implementation QA Diff Review — Ticket {ticket_id}",
        "## Signed-Off ImplementationSpec\n"
        + json.dumps(spec.model_dump(exclude={"model_routing"}), indent=2),
        "## Signed-Off TestPlan\n"
        + json.dumps(test_plan.model_dump(exclude={"model_routing"}), indent=2),
        "## VerificationReport Summary\n"
        + json.dumps(
            {
                "overall_passed": verification_report.get("overall_passed"),
                "gate_results": verification_report.get("gate_results", []),
            },
            indent=2,
        ),
        f"## Final Git Diff\n```diff\n{git_diff}\n```",
    ]
    if hydrated_context:
        sections.append(
            "## Pre-Hydrated Knowledge Context\n" + json.dumps(hydrated_context, indent=2)
        )
    sections.append(
        "## Required JSON Keys\n"
        '{"ticket_id": str, "qa_sign_off": "APPROVED"|"NEEDS_CODE_REVISION", '
        '"unmet_acceptance_criteria": [str], "missing_or_weak_tests": [str], '
        '"review_notes": str, "discovered_insights": [], "invalidated_knowledge_ids": []}'
    )
    return "\n\n".join(sections)
