from pathlib import Path

from langgraph.types import Command

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.deliberation.schemas import (
    AuditVerdict,
    DeliberationResult,
    FileModificationPlan,
    ImplementationSpec,
    TestCaseSpec,
    TestPlan,
)
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.circuit_breaker import TicketCircuitBreaker
from batuta.governance.config import CircuitBreakerConfig, HitlPoliciesConfig
from batuta.governance.policies import GovernancePolicyEngine
from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver
from batuta.graph.state import BatutaWorkflowState, HumanApprovalDecision
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _routing(rank: int = 3) -> ModelBindingMetadata:
    return ModelBindingMetadata(
        requested_rank=rank,
        resolved_rank=rank,
        max_configured_rank=4,
        resolved_provider="openai",
        resolved_model="gpt-4o",
    )


def _breaking_delib_orchestrator(registry: ModelRegistry) -> BatutaGroupChatOrchestrator:
    orch = BatutaGroupChatOrchestrator(registry, dry_run=True)

    def _run_debate(**kw) -> DeliberationResult:
        ticket_id = str(kw["ticket_id"])
        spec = ImplementationSpec(
            model_routing=_routing(),
            spec_id=f"SPEC-{ticket_id}",
            ticket_id=ticket_id,
            architectural_summary="Breaking API v2 contract update",
            file_plans=[
                FileModificationPlan(
                    file_path="src/app.py",
                    action="MODIFY",
                    responsibilities="Update public API contract",
                )
            ],
            step_by_step_instructions=["Update src/app.py"],
            modularity_and_complexity_notes="Clean",
            breaking_change=True,
            implementer_min_rank=2,
            consensus_status="FINALIZED",
        )
        tp = TestPlan(
            model_routing=_routing(),
            plan_id=f"PLAN-{ticket_id}",
            ticket_id=ticket_id,
            acceptance_criteria=["API v2 passes"],
            test_cases=[
                TestCaseSpec(
                    test_name="test_api_v2",
                    test_type="UNIT",
                    target_file="tests/test_app.py",
                    given_preconditions="clean",
                    when_action="invoke",
                    then_expected_outcome="ok",
                )
            ],
            minimum_coverage_expectations="100%",
            qa_sign_off="APPROVED",
        )
        av = AuditVerdict(
            model_routing=_routing(),
            audit_id=f"AUD-{ticket_id}",
            ticket_id=ticket_id,
            phase="PRE_IMPLEMENTATION_DESIGN",
            verdict="APPROVED",
            standards_compliance_notes="Approved pending HITL breaking change review",
        )
        return DeliberationResult(
            ticket_id=ticket_id,
            turns_used=3,
            converged=True,
            requires_breaking_change_hitl=True,
            implementation_spec=spec,
            test_plan=tp,
            audit_verdict=av,
        )

    orch.run_debate = _run_debate  # type: ignore[method-assign]
    return orch


def _make_deps(tmp_path: Path) -> WorkflowDependencies:
    registry = ModelRegistry("config/models.yaml")
    telemetry = TelemetryStore(tmp_path / "telemetry.db")
    return WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "knowledge"),
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        deliberation_orchestrator=_breaking_delib_orchestrator(registry),
        peer_reviewer=PostImplementationPeerReviewer(registry, dry_run=True),
        telemetry_store=telemetry,
        circuit_breaker=TicketCircuitBreaker(CircuitBreakerConfig(), telemetry),
        governance_policy=GovernancePolicyEngine(HitlPoliciesConfig()),
        audit_log=GovernanceAuditLog(tmp_path / "audit.db"),
    )


def test_sqlite_checkpointer_persists_hitl_interrupt_and_resumes_in_fresh_instance(
    tmp_path: Path,
) -> None:
    cp_db = tmp_path / "cp.db"
    thread_id = "batuta-SQLITE-1"
    cfg = {"configurable": {"thread_id": thread_id}}

    # Process A: run until BREAKING_CHANGE HITL interrupt
    saver_a = SqliteCheckpointSaver(cp_db)
    deps_a = _make_deps(tmp_path)
    graph_a = build_workflow_graph(deps_a, checkpointer=saver_a)

    initial_state: BatutaWorkflowState = {
        "task": {
            "ticket_id": "SQLITE-1",
            "repo_url": str(tmp_path),
            "base_branch": "main",
            "title": "Breaking API change for sqlite durability test",
            "description": "Contains BREAKING CHANGE to trigger deliberation HITL",
            "target_files": ["src/app.py"],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": thread_id,
        "sandbox_id": None,
        "branch_name": "batuta/SQLITE-1",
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

    paused = graph_a.invoke(initial_state, config=cfg)
    assert "__interrupt__" in paused

    # Discard Process A objects completely
    del graph_a, saver_a, deps_a

    # Process B: brand-new SqliteCheckpointSaver & graph (simulating separate OS process)
    saver_b = SqliteCheckpointSaver(cp_db)
    assert thread_id in saver_b.list_thread_ids()

    deps_b = _make_deps(tmp_path)
    graph_b = build_workflow_graph(deps_b, checkpointer=saver_b)

    # Control service discovers the paused CLI thread even though it is not in BacklogStore
    backlog = BacklogStore(tmp_path / "backlog.db")
    scheduler = DualTrackScheduler(
        backlog_store=backlog,
        triage_router=TriageRouterAgent(deps_b.model_registry, dry_run=True),
    )
    assert deps_b.telemetry_store is not None and deps_b.audit_log is not None
    service = BatutaControlService(
        graph=graph_b,
        backlog_store=backlog,
        scheduler=scheduler,
        knowledge_store=deps_b.knowledge_store,
        telemetry_store=deps_b.telemetry_store,
        audit_log=deps_b.audit_log,
    )
    pending = service.call_tool("list_pending_approvals", {})["pending_approvals"]
    assert any(p["thread_id"] == thread_id for p in pending)

    decision = HumanApprovalDecision(
        thread_id=thread_id,
        decision="APPROVE",
        reviewer_identity="ops@example.com",
    )
    resumed = graph_b.invoke(Command(resume=decision.model_dump()), config=cfg)
    assert resumed["status"] in ("PR_CREATED", "RETROSPECTIVE_COMPLETE")
    assert resumed["pr_url"] == "https://github.com/dry-run/repo/pull/SQLITE-1"

    # Verify delete_thread cleans SQLite cleanly
    saver_b.delete_thread(thread_id)
    assert thread_id not in SqliteCheckpointSaver(cp_db).list_thread_ids()
