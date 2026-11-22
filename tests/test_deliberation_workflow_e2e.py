from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.deliberation.schemas import (
    AuditVerdict,
    DeliberationResult,
    FileModificationPlan,
    ImplementationSpec,
    PeerReviewResult,
    QADiffReviewVerdict,
    TestCaseSpec,
    TestPlan,
)
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import WorkflowDependencies, WorkflowOptions, build_workflow_graph

_DELIB_ONLY_OPTS = WorkflowOptions(
    enable_triage_governance=False,
    enable_preemption=False,
    enable_curator_agent=False,
    enable_telemetry_and_breakers=False,
    enable_post_patch_policy=False,
)
from batuta.knowledge.schemas import CandidateInsight, KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import SandboxManager
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import GateCheckResult, VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _routing(rank: int = 4) -> ModelBindingMetadata:
    return ModelBindingMetadata(
        requested_rank=rank,
        resolved_rank=rank,
        max_configured_rank=4,
        resolved_provider="anthropic",
        resolved_model="claude-3-7-sonnet-20250219",
    )


def _initial_state(ticket_id: str, repo_url: str, target_files: list[str]) -> BatutaWorkflowState:
    return {
        "task": {
            "ticket_id": ticket_id,
            "repo_url": repo_url,
            "base_branch": "main",
            "title": "Deliberation workflow test",
            "description": "Implement feature with full deliberation & peer review.",
            "target_files": target_files,
            "test_commands": ["pytest -q"],
            "lint_commands": ["ruff check ."],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": f"batuta-{ticket_id}",
        "sandbox_id": None,
        "branch_name": f"batuta/{ticket_id}",
        "current_rank": 1,
        "attempt_number": 1,
        "hydrated_context": None,
        "patch_result": None,
        "verification_report": None,
        "failure_diagnostics": [],
        "session_annotations": [],
        "retrospective_report": None,
        "status": "INGESTED",
        "pr_url": None,
    }


def _make_delib(
    ticket_id: str,
    *,
    converged: bool = True,
    breaking_change: bool = False,
    implementer_min_rank: int = 2,
    insights: list[CandidateInsight] | None = None,
    invalidated: list[str] | None = None,
) -> DeliberationResult:
    spec = ImplementationSpec(
        model_routing=_routing(),
        spec_id=f"SPEC-{ticket_id}",
        ticket_id=ticket_id,
        architectural_summary="Scoped modular change",
        design_patterns_applied=["Facade"],
        file_plans=[
            FileModificationPlan(
                file_path="src/a.py",
                action="MODIFY",
                responsibilities="Update module",
            )
        ],
        step_by_step_instructions=["Update src/a.py"],
        modularity_and_complexity_notes="Clean",
        breaking_change=breaking_change,
        implementer_min_rank=implementer_min_rank,
        consensus_status="FINALIZED" if converged else "DRAFT",
    )
    tp = TestPlan(
        model_routing=_routing(),
        plan_id=f"PLAN-{ticket_id}",
        ticket_id=ticket_id,
        acceptance_criteria=["Works cleanly"],
        test_cases=[
            TestCaseSpec(
                test_name="test_ok",
                test_type="UNIT",
                target_file="tests/test_a.py",
                given_preconditions="clean",
                when_action="run",
                then_expected_outcome="passes",
            )
        ],
        minimum_coverage_expectations="100%",
        qa_sign_off="APPROVED" if converged else "NEEDS_SPEC_REVISION",
    )
    av = AuditVerdict(
        model_routing=_routing(),
        audit_id=f"AUD-{ticket_id}",
        ticket_id=ticket_id,
        phase="PRE_IMPLEMENTATION_DESIGN",
        verdict="APPROVED" if converged else "REJECTED_VETO",
        standards_compliance_notes="Reviewed",
        veto_reason="" if converged else "Unresolved security concern",
    )
    return DeliberationResult(
        ticket_id=ticket_id,
        converged=converged,
        turns_used=3 if converged else 6,
        implementation_spec=spec,
        test_plan=tp,
        audit_verdict=av,
        requires_breaking_change_hitl=breaking_change,
        deadlock_reason=None if converged else "Deadlock at turn 6",
        discovered_insights=insights or [],
        invalidated_knowledge_ids=invalidated or [],
    )


def _passing_gate_runner(registry: ModelRegistry) -> VerificationGateRunner:
    runner = VerificationGateRunner(max_configured_rank=registry.max_rank, max_attempts=3)

    def _pass_all(
        ticket_id,
        attempt_number,
        current_rank,
        task,
        sandbox_manager,
        session_id,
        model_registry,
        test_plan=None,
    ):
        c = model_registry.get_candidates(1)[0]
        routing = ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=model_registry.max_rank,
            resolved_provider=c.provider,
            resolved_model=c.model,
        )
        return runner.evaluate_gates(
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            current_rank=current_rank,
            model_routing=routing,
            executor=lambda gate: GateCheckResult(
                gate_name=gate, passed=True, exit_code=0, concise_error_summary=""
            ),
        )

    runner.run_in_sandbox = _pass_all  # type: ignore[method-assign]
    return runner


def test_deliberation_happy_path_debate_implement_verify_peer_review_pr_and_retrospective(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    store = KnowledgeStore(tmp_path / "knowledge")
    store.entries["INV-OLD"] = KnowledgeEntry(
        entry_id="INV-OLD",
        category="INVARIANT",
        target_files=["src/a.py"],
        content="Outdated rule",
        state="ACTIVE",
    )

    orch = BatutaGroupChatOrchestrator(registry, dry_run=True)
    debate_insight = CandidateInsight(
        category="INVARIANT",
        target_files=["src/a.py"],
        summary="Module a.py must stay stateless",
        evidence="Identified during architectural debate",
    )
    orch.run_debate = lambda **kw: _make_delib(  # type: ignore[method-assign]
        kw["ticket_id"],
        converged=True,
        implementer_min_rank=2,
        insights=[debate_insight],
        invalidated=["INV-OLD"],
    )

    reviewer = PostImplementationPeerReviewer(registry, dry_run=True)
    review_insight = CandidateInsight(
        category="GOTCHA",
        target_files=["src/a.py"],
        summary="Always validate empty payload in a.py",
        evidence="Spotted during post-implementation code review",
    )
    reviewer.review_patch = lambda **kw: PeerReviewResult(  # type: ignore[method-assign]
        ticket_id=kw["ticket_id"],
        approved=True,
        vetoed=False,
        audit_verdict=AuditVerdict(
            model_routing=_routing(),
            audit_id="AUD-DIFF-1",
            ticket_id=kw["ticket_id"],
            phase="POST_IMPLEMENTATION_DIFF",
            verdict="APPROVED",
            standards_compliance_notes="Clean",
        ),
        qa_verdict=QADiffReviewVerdict(
            model_routing=_routing(),
            ticket_id=kw["ticket_id"],
            qa_sign_off="APPROVED",
            review_notes="Tests complete",
        ),
        discovered_insights=[review_insight],
    )

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_passing_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=True,
        dry_run_vcs=True,
        deliberation_orchestrator=orch,
        peer_reviewer=reviewer,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver(), options=_DELIB_ONLY_OPTS)
    final_state = graph.invoke(
        _initial_state("P2-HAPPY", str(tmp_path), ["src/a.py"]),
        config={"configurable": {"thread_id": "batuta-P2-HAPPY"}},
    )

    assert final_state["current_rank"] == 2
    assert final_state["patch_result"]["current_rank"] == 2
    assert final_state["pr_url"] == "https://github.com/dry-run/repo/pull/P2-HAPPY"
    assert final_state["status"] == "RETROSPECTIVE_COMPLETE"
    assert sandbox_mgr._active_sessions == {}
    assert "LES-P2-HAPPY-1" in store.entries
    assert "LES-P2-HAPPY-2" in store.entries
    assert store.entries["INV-OLD"].state == "SUSPECT"


def test_deliberation_debate_deadlock_triggers_hitl_and_revise_resumes_debate(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    store = KnowledgeStore(tmp_path / "knowledge")

    debate_calls = 0
    received_guidance: list[str | None] = []
    orch = BatutaGroupChatOrchestrator(registry, dry_run=True)

    def _debate_then_converge(**kw):
        nonlocal debate_calls
        debate_calls += 1
        received_guidance.append(kw.get("human_revision_notes"))
        return _make_delib(kw["ticket_id"], converged=(debate_calls >= 2))

    orch.run_debate = _debate_then_converge  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_passing_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        deliberation_orchestrator=orch,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver(), options=_DELIB_ONLY_OPTS)
    config = {"configurable": {"thread_id": "batuta-P2-DEAD"}}

    interrupted = graph.invoke(
        _initial_state("P2-DEAD", str(tmp_path), ["src/a.py"]), config=config
    )
    assert "__interrupt__" in interrupted
    assert interrupted["hitl_stage"] == "DEBATE_DEADLOCK"
    assert interrupted["sandbox_id"] is None

    resumed = graph.invoke(
        Command(
            resume={
                "thread_id": "batuta-P2-DEAD",
                "decision": "REVISE",
                "reviewer_identity": "arch@lead",
                "revision_instructions": "Avoid singleton",
            }
        ),
        config=config,
    )
    assert received_guidance == [None, "Avoid singleton"]
    assert resumed["pr_url"] == "https://github.com/dry-run/repo/pull/P2-DEAD"
    assert resumed["status"] == "RETROSPECTIVE_COMPLETE"


def test_deliberation_breaking_change_requires_hitl_approval_before_sandbox(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    store = KnowledgeStore(tmp_path / "knowledge")

    orch = BatutaGroupChatOrchestrator(registry, dry_run=True)
    orch.run_debate = lambda **kw: _make_delib(  # type: ignore[method-assign]
        kw["ticket_id"], converged=True, breaking_change=True
    )

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_passing_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        deliberation_orchestrator=orch,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver(), options=_DELIB_ONLY_OPTS)
    config = {"configurable": {"thread_id": "batuta-P2-BRK"}}

    interrupted = graph.invoke(_initial_state("P2-BRK", str(tmp_path), ["src/a.py"]), config=config)
    assert "__interrupt__" in interrupted
    assert interrupted["hitl_stage"] == "BREAKING_CHANGE"
    assert interrupted["sandbox_id"] is None

    resumed = graph.invoke(
        Command(
            resume={
                "thread_id": "batuta-P2-BRK",
                "decision": "APPROVE",
                "reviewer_identity": "eng@director",
            }
        ),
        config=config,
    )
    assert resumed["pr_url"] == "https://github.com/dry-run/repo/pull/P2-BRK"
    assert resumed["status"] == "RETROSPECTIVE_COMPLETE"


def test_deliberation_peer_review_rework_once_then_two_strike_veto_escalates_hitl(tmp_path):
    registry = ModelRegistry("config/models.yaml")

    # Subtest A: 1st peer review returns CHANGES_REQUIRED -> loops via peer_review_rework -> 2nd approves
    sandbox_a = SandboxManager("config/sandbox.yaml", dry_run=True)
    reviewer_a = PostImplementationPeerReviewer(registry, dry_run=True)
    review_calls_a = 0
    seen_sandboxes_a: list[str] = []

    def _review_once_then_approve(**kw):
        nonlocal review_calls_a
        review_calls_a += 1
        seen_sandboxes_a.extend(list(sandbox_a._active_sessions.keys()))
        if review_calls_a == 1:
            return PeerReviewResult(
                ticket_id=kw["ticket_id"],
                approved=False,
                vetoed=False,
                actionable_remediation=["[SECURITY_MEDIUM] Add bounds check"],
            )
        return PeerReviewResult(
            ticket_id=kw["ticket_id"],
            approved=True,
            vetoed=False,
            audit_verdict=AuditVerdict(
                model_routing=_routing(),
                audit_id="AUD-OK",
                ticket_id=kw["ticket_id"],
                phase="POST_IMPLEMENTATION_DIFF",
                verdict="APPROVED",
                standards_compliance_notes="Bounds check added",
            ),
            qa_verdict=QADiffReviewVerdict(
                model_routing=_routing(),
                ticket_id=kw["ticket_id"],
                qa_sign_off="APPROVED",
                review_notes="Good",
            ),
        )

    reviewer_a.review_patch = _review_once_then_approve  # type: ignore[method-assign]
    deps_a = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "k_a"),
        sandbox_manager=sandbox_a,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_passing_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        peer_reviewer=reviewer_a,
    )
    graph_a = build_workflow_graph(deps_a, checkpointer=MemorySaver(), options=_DELIB_ONLY_OPTS)
    res_a = graph_a.invoke(
        _initial_state("P2-REWORK", str(tmp_path), ["src/a.py"]),
        config={"configurable": {"thread_id": "batuta-P2-REWORK"}},
    )
    assert review_calls_a == 2
    assert len(set(seen_sandboxes_a)) == 1  # sandbox stayed alive across rework
    assert res_a["current_rank"] == 2
    assert res_a["pr_url"] == "https://github.com/dry-run/repo/pull/P2-REWORK"

    # Subtest B: Two consecutive REJECTED_VETO verdicts escalate immediately to HITL without PR
    sandbox_b = SandboxManager("config/sandbox.yaml", dry_run=True)
    reviewer_b = PostImplementationPeerReviewer(registry, dry_run=True)
    reviewer_b.review_patch = lambda **kw: PeerReviewResult(  # type: ignore[method-assign]
        ticket_id=kw["ticket_id"],
        approved=False,
        vetoed=True,
        actionable_remediation=["[SECURITY_VETO]: Critical injection flaw remains"],
    )
    deps_b = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "k_b"),
        sandbox_manager=sandbox_b,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_passing_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        peer_reviewer=reviewer_b,
    )
    graph_b = build_workflow_graph(deps_b, checkpointer=MemorySaver(), options=_DELIB_ONLY_OPTS)
    interrupted_b = graph_b.invoke(
        _initial_state("P2-VETO2", str(tmp_path), ["src/a.py"]),
        config={"configurable": {"thread_id": "batuta-P2-VETO2"}},
    )
    assert "__interrupt__" in interrupted_b
    assert interrupted_b["peer_review_rejections"] == 2
    assert interrupted_b["pr_url"] is None
    assert sandbox_b._active_sessions == {}
