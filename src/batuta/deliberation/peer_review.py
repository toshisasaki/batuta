import contextvars
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from batuta.deliberation.personas import (
    QATestStrategistAgent,
    SecurityStandardsAuditorAgent,
)
from batuta.deliberation.schemas import (
    AuditVerdict,
    ImplementationSpec,
    PeerReviewResult,
    QADiffReviewVerdict,
    TestPlan,
)
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.verification.diff_validator import DiffSpecValidator


class PostImplementationPeerReviewer:
    """Post-implementation Code Review gate combining deterministic diff checks, Security, and QA."""

    def __init__(
        self,
        model_registry: ModelRegistry,
        security_auditor: SecurityStandardsAuditorAgent | None = None,
        qa_strategist: QATestStrategistAgent | None = None,
        diff_validator: DiffSpecValidator | None = None,
        dry_run: bool = False,
    ) -> None:
        self.model_registry = model_registry
        self.security_auditor = security_auditor or SecurityStandardsAuditorAgent(model_registry)
        self.qa_strategist = qa_strategist or QATestStrategistAgent(model_registry)
        self.diff_validator = diff_validator or DiffSpecValidator()
        self.dry_run = dry_run

    def review_patch(
        self,
        ticket_id: str,
        workspace_path: str,
        spec: ImplementationSpec,
        test_plan: TestPlan,
        patch_result: dict[str, Any],
        verification_report: dict[str, Any],
        hydrated_context: dict[str, Any] | None = None,
    ) -> PeerReviewResult:
        diff_errors = self.diff_validator.validate_against_spec_and_test_plan(
            workspace_path=workspace_path,
            modified_files=patch_result.get("modified_files", []),
            added_test_files=patch_result.get("added_test_files", []),
            spec=spec,
            test_plan=test_plan,
            dry_run=self.dry_run,
        )

        if self.dry_run:
            top_rank = self.model_registry.max_rank
            top_ep = self.model_registry.get_candidates(top_rank)[0]
            routing = ModelBindingMetadata(
                requested_rank=top_rank,
                resolved_rank=top_rank,
                max_configured_rank=top_rank,
                resolved_provider=top_ep.provider,
                resolved_model=top_ep.model,
                fallback_index=0,
            )
            audit_verdict = AuditVerdict(
                model_routing=routing,
                audit_id=f"AUD-DIFF-{ticket_id}-DRYRUN",
                ticket_id=ticket_id,
                phase="POST_IMPLEMENTATION_DIFF",
                verdict="APPROVED" if not diff_errors else "CHANGES_REQUIRED",
                findings=[],
                standards_compliance_notes="Dry-run post-implementation diff audit.",
                veto_reason="",
            )
            qa_verdict = QADiffReviewVerdict(
                model_routing=routing,
                ticket_id=ticket_id,
                qa_sign_off="APPROVED" if not diff_errors else "NEEDS_CODE_REVISION",
                review_notes="Dry-run post-implementation QA diff review.",
            )
            return PeerReviewResult(
                ticket_id=ticket_id,
                approved=not diff_errors,
                vetoed=False,
                diff_validation_errors=diff_errors,
                audit_verdict=audit_verdict,
                qa_verdict=qa_verdict,
                actionable_remediation=[f"[SPEC_DIFF_CHECK]: {err}" for err in diff_errors],
            )

        if self.model_registry.has_agy_cli:
            # Keep local agy subagent calls strictly sequential on consumer subscriptions and let
            # agy inspect `git diff` and modified files directly in the workspace via its own tools.
            changed_files = list(
                dict.fromkeys(
                    [
                        *(patch_result.get("modified_files") or []),
                        *(patch_result.get("added_test_files") or []),
                    ]
                )
            )
            diff_hint = (
                "Inspect the current workspace changes directly using your own built-in tools "
                "(e.g., `git status`, `git diff`, and reading modified/test files).\n"
                f"Changed files reported: {', '.join(changed_files) or '(inspect git status)'}"
            )
            audit_verdict = self.security_auditor.audit_diff(
                ticket_id=ticket_id,
                spec=spec,
                test_plan=test_plan,
                git_diff=diff_hint,
                verification_report=verification_report,
                hydrated_context=hydrated_context,
                workspace_path=workspace_path,
            )
            qa_verdict = self.qa_strategist.review_post_implementation_diff(
                ticket_id=ticket_id,
                spec=spec,
                test_plan=test_plan,
                git_diff=diff_hint,
                verification_report=verification_report,
                hydrated_context=hydrated_context,
                workspace_path=workspace_path,
            )
        else:
            git_diff = self.diff_validator.extract_workspace_diff(workspace_path)
            sec_ctx = contextvars.copy_context()
            qa_ctx = contextvars.copy_context()
            pool = ThreadPoolExecutor(max_workers=2)
            try:
                sec_future = pool.submit(
                    sec_ctx.run,
                    self.security_auditor.audit_diff,
                    ticket_id=ticket_id,
                    spec=spec,
                    test_plan=test_plan,
                    git_diff=git_diff,
                    verification_report=verification_report,
                    hydrated_context=hydrated_context,
                    workspace_path=workspace_path,
                )
                qa_future = pool.submit(
                    qa_ctx.run,
                    self.qa_strategist.review_post_implementation_diff,
                    ticket_id=ticket_id,
                    spec=spec,
                    test_plan=test_plan,
                    git_diff=git_diff,
                    verification_report=verification_report,
                    hydrated_context=hydrated_context,
                    workspace_path=workspace_path,
                )
                audit_verdict = sec_future.result()
                qa_verdict = qa_future.result()
            except Exception:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            else:
                pool.shutdown(wait=True)

        vetoed = audit_verdict.verdict == "REJECTED_VETO"
        approved = (
            not diff_errors
            and audit_verdict.verdict == "APPROVED"
            and qa_verdict.qa_sign_off == "APPROVED"
        )

        remediation: list[str] = [f"[SPEC_DIFF_CHECK]: {err}" for err in diff_errors]
        for finding in audit_verdict.findings:
            remediation.append(
                f"[SECURITY_{finding.severity}] {finding.rule_id} ({finding.location}): "
                f"{finding.remediation_requirement}"
            )
        if audit_verdict.veto_reason:
            remediation.append(f"[SECURITY_VETO]: {audit_verdict.veto_reason}")
        for item in qa_verdict.unmet_acceptance_criteria:
            remediation.append(f"[QA_REVIEW]: {item}")
        for item in qa_verdict.missing_or_weak_tests:
            remediation.append(f"[QA_REVIEW]: {item}")

        seen_insights: set[tuple[str, str, tuple[str, ...]]] = set()
        discovered_insights = []
        for ins in (*audit_verdict.discovered_insights, *qa_verdict.discovered_insights):
            key = (ins.category, ins.summary.strip().lower(), tuple(sorted(ins.target_files)))
            if key not in seen_insights:
                seen_insights.add(key)
                discovered_insights.append(ins)
        invalidated_ids = list(
            dict.fromkeys(
                [
                    *audit_verdict.invalidated_knowledge_ids,
                    *qa_verdict.invalidated_knowledge_ids,
                ]
            )
        )

        return PeerReviewResult(
            ticket_id=ticket_id,
            approved=approved,
            vetoed=vetoed,
            diff_validation_errors=diff_errors,
            audit_verdict=audit_verdict,
            qa_verdict=qa_verdict,
            actionable_remediation=remediation,
            discovered_insights=discovered_insights,
            invalidated_knowledge_ids=invalidated_ids,
        )
