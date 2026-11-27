import pytest

from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.deliberation.personas import QATestStrategistAgent, SecurityStandardsAuditorAgent
from batuta.deliberation.schemas import (
    AuditVerdict,
    FileModificationPlan,
    ImplementationSpec,
    QADiffReviewVerdict,
    TestCaseSpec,
    TestPlan,
)
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.vcs.pr_publisher import DraftPRPublisher


def _routing() -> ModelBindingMetadata:
    return ModelBindingMetadata(
        requested_rank=4,
        resolved_rank=4,
        max_configured_rank=4,
        resolved_provider="anthropic",
        resolved_model="claude-3-7-sonnet-20250219",
    )


def test_peer_review_approves_clean_diff_and_blocks_missing_tests(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def run(): return 1\n", encoding="utf-8")

    spec = ImplementationSpec(
        model_routing=_routing(),
        spec_id="SPEC-PR-1",
        ticket_id="T-PR-1",
        architectural_summary="Add run helper",
        file_plans=[
            FileModificationPlan(
                file_path="src/app.py",
                action="MODIFY",
                responsibilities="Add run()",
            )
        ],
        step_by_step_instructions=["Add run()"],
        modularity_and_complexity_notes="Clean",
        consensus_status="FINALIZED",
    )
    test_plan = TestPlan(
        model_routing=_routing(),
        plan_id="PLAN-PR-1",
        ticket_id="T-PR-1",
        acceptance_criteria=["run returns 1"],
        test_cases=[
            TestCaseSpec(
                test_name="test_run_returns_one",
                test_type="UNIT",
                target_file="tests/test_app.py",
                given_preconditions="none",
                when_action="run()",
                then_expected_outcome="returns 1",
            )
        ],
        minimum_coverage_expectations="100%",
        qa_sign_off="APPROVED",
    )

    sec = SecurityStandardsAuditorAgent(registry)
    qa = QATestStrategistAgent(registry)
    sec.audit_diff = lambda **kw: AuditVerdict(  # type: ignore[method-assign]
        model_routing=_routing(),
        audit_id="AUD-DIFF-1",
        ticket_id=kw["ticket_id"],
        phase="POST_IMPLEMENTATION_DIFF",
        verdict="APPROVED",
        findings=[],
        standards_compliance_notes="Clean diff",
    )
    qa.review_post_implementation_diff = lambda **kw: QADiffReviewVerdict(  # type: ignore[method-assign]
        model_routing=_routing(),
        ticket_id=kw["ticket_id"],
        qa_sign_off="APPROVED",
        review_notes="All tests verified",
    )

    reviewer = PostImplementationPeerReviewer(
        registry, security_auditor=sec, qa_strategist=qa, dry_run=False
    )
    # Missing required test file -> rejected even when LLM reviewers approve
    res_missing = reviewer.review_patch(
        ticket_id="T-PR-1",
        workspace_path=str(tmp_path),
        spec=spec,
        test_plan=test_plan,
        patch_result={"modified_files": ["src/app.py"], "added_test_files": []},
        verification_report={"overall_passed": True, "gate_results": []},
    )
    assert res_missing.approved is False
    assert any("tests/test_app.py" in err for err in res_missing.diff_validation_errors)

    # Create required test file -> approved
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text(
        "def test_run_returns_one():\n    assert True\n", encoding="utf-8"
    )
    res_ok = reviewer.review_patch(
        ticket_id="T-PR-1",
        workspace_path=str(tmp_path),
        spec=spec,
        test_plan=test_plan,
        patch_result={"modified_files": ["src/app.py"], "added_test_files": ["tests/test_app.py"]},
        verification_report={"overall_passed": True, "gate_results": []},
    )
    assert res_ok.approved is True
    assert res_ok.vetoed is False


def test_pr_publisher_blocks_unapproved_peer_review_and_renders_debate_summary():
    publisher = DraftPRPublisher()
    routing = _routing()
    valid_verification = {
        "overall_passed": True,
        "gate_results": [
            {"gate_name": "GITLEAKS_SECRETS", "passed": True, "exit_code": 0},
        ],
    }

    with pytest.raises(PermissionError, match="peer review"):
        publisher.publish(
            workspace_path=".",
            branch_name="batuta/T-BLK",
            base_branch="main",
            ticket_id="T-BLK",
            title="Blocked PR",
            routing=routing,
            attempt_number=1,
            verification_report=valid_verification,
            peer_review_result={"approved": False},
            dry_run=True,
        )

    body = publisher.build_pr_body(
        ticket_id="T-OK",
        routing=routing,
        attempt_number=1,
        verification_report=valid_verification,
        deliberation_result={
            "turns_used": 3,
            "implementation_spec": {
                "architectural_summary": "Clean modular refactor",
                "design_patterns_applied": ["Strategy"],
            },
            "test_plan": {"acceptance_criteria": ["All edge cases pass"]},
            "audit_verdict": {"verdict": "APPROVED"},
        },
        peer_review_result={
            "approved": True,
            "audit_verdict": {
                "verdict": "APPROVED",
                "standards_compliance_notes": "Zero OWASP issues",
            },
            "qa_verdict": {"qa_sign_off": "APPROVED"},
        },
    )
    assert "### Architectural Deliberation & Test Strategy" in body
    assert "### Post-Implementation Security & QA Diff Review" in body
    assert "Clean modular refactor" in body
    assert "Zero OWASP issues" in body


def test_peer_review_runs_security_and_qa_concurrently_with_telemetry_context(
    tmp_path, monkeypatch
) -> None:
    import threading
    import time

    from batuta.deliberation.peer_review import PostImplementationPeerReviewer
    from batuta.deliberation.schemas import (
        AuditVerdict,
        FileModificationPlan,
        ImplementationSpec,
        QADiffReviewVerdict,
        TestPlan,
    )
    from batuta.gateway.model_registry import (
        _TELEMETRY_CONTEXT,
        ModelBindingMetadata,
        ModelRegistry,
        active_telemetry_context,
    )

    registry = ModelRegistry("config/models.yaml")
    reviewer = PostImplementationPeerReviewer(registry, dry_run=False)
    routing = ModelBindingMetadata(
        requested_rank=3,
        resolved_rank=3,
        max_configured_rank=4,
        resolved_provider="openai",
        resolved_model="gpt-4o",
    )
    barrier = threading.Barrier(2, timeout=3.0)
    seen_contexts: list[dict[str, str] | None] = []

    def _sec_audit(**kwargs):
        del kwargs
        seen_contexts.append(_TELEMETRY_CONTEXT.get())
        barrier.wait()
        time.sleep(0.02)
        return AuditVerdict(
            model_routing=routing,
            audit_id="AUD-PAR-1",
            ticket_id="PAR-1",
            phase="POST_IMPLEMENTATION_DIFF",
            verdict="APPROVED",
            standards_compliance_notes="Clean",
        )

    def _qa_review(**kwargs):
        del kwargs
        seen_contexts.append(_TELEMETRY_CONTEXT.get())
        barrier.wait()
        time.sleep(0.02)
        return QADiffReviewVerdict(
            model_routing=routing,
            ticket_id="PAR-1",
            qa_sign_off="APPROVED",
            review_notes="Tests pass",
        )

    monkeypatch.setattr(reviewer.security_auditor, "audit_diff", _sec_audit)
    monkeypatch.setattr(reviewer.qa_strategist, "review_post_implementation_diff", _qa_review)

    spec = ImplementationSpec(
        model_routing=routing,
        spec_id="SPEC-PAR-1",
        ticket_id="PAR-1",
        architectural_summary="Parallel review test",
        file_plans=[FileModificationPlan(file_path="a.py", action="MODIFY", responsibilities="x")],
        step_by_step_instructions=["edit a.py"],
        modularity_and_complexity_notes="ok",
        consensus_status="FINALIZED",
    )
    test_plan = TestPlan(
        model_routing=routing,
        plan_id="PLAN-PAR-1",
        ticket_id="PAR-1",
        acceptance_criteria=["works"],
        test_cases=[],
        minimum_coverage_expectations="100%",
        qa_sign_off="APPROVED",
    )

    with active_telemetry_context(ticket_id="PAR-1", thread_id="batuta-PAR-1", phase="CODE_REVIEW"):
        res = reviewer.review_patch(
            ticket_id="PAR-1",
            workspace_path=str(tmp_path),
            spec=spec,
            test_plan=test_plan,
            patch_result={"modified_files": ["a.py"], "added_test_files": []},
            verification_report={"overall_passed": True},
        )

    assert res.approved is True
    assert len(seen_contexts) == 2
    assert all(c is not None and c["ticket_id"] == "PAR-1" for c in seen_contexts)
