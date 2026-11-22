from langgraph.checkpoint.memory import MemorySaver

from batuta.backlog.scheduler import DualTrackScheduler, PreemptionCoordinator
from batuta.backlog.store import BacklogStore
from batuta.benchmark.runner import BenchmarkSuiteRunner
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.circuit_breaker import TicketCircuitBreaker
from batuta.governance.config import CircuitBreakerConfig
from batuta.governance.notifications import InterruptNotifier
from batuta.governance.policies import GovernancePolicyEngine
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import GateCheckResult, VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _pass_gate_runner(registry: ModelRegistry) -> VerificationGateRunner:
    runner = VerificationGateRunner(max_configured_rank=registry.max_rank, max_attempts=3)

    def _run(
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

    runner.run_in_sandbox = _run  # type: ignore[method-assign]
    return runner


def test_benchmark_suite_runner_evaluates_profiles_and_recommends_optimal_routing():
    registry = ModelRegistry("config/models.yaml")
    runner = BenchmarkSuiteRunner(registry)
    report = runner.run("config/benchmarks.yaml")

    assert len(report.evaluated_profiles) == 3
    by_name = {p.profile_name: p for p in report.evaluated_profiles}
    assert by_name["local_first_step_up"].resolution_rate == 1.0
    assert by_name["top_rank_only"].resolution_rate == 1.0
    assert (
        by_name["local_first_step_up"].cost_per_resolved_case_usd
        < by_name["top_rank_only"].cost_per_resolved_case_usd
    )
    assert report.recommended_profile != "top_rank_only"
    assert "implementer_coder" in report.recommended_agent_overrides


def test_unattended_multi_ticket_operation_within_budget_zero_unapproved_high_risk_merges(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "tel.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    notifier = InterruptNotifier()
    preemption = PreemptionCoordinator(backlog)
    scheduler = DualTrackScheduler(
        backlog_store=backlog,
        triage_router=TriageRouterAgent(registry, dry_run=True),
        preemption=preemption,
    )

    # Queue 1 low-risk Track B bug, 1 high-risk migration Track B bug, and 1 Track A feature
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="BUG-LOW",
            source="AUTONOMOUS_SCANNER",
            title="Fix helper formatting",
            description="Minor bug fix",
            repo_url=str(tmp_path),
            target_files=["src/helper.py"],
            labels=["type:bug", "agent:queued"],
            finding_category="BUG",
            finding_severity="HIGH",
        )
    )
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="BUG-MIG",
            source="AUTONOMOUS_SCANNER",
            title="Update users migration",
            description="Schema change",
            repo_url=str(tmp_path),
            target_files=["migrations/001.sql"],
            labels=["type:bug", "agent:queued"],
            finding_category="SECURITY",
            finding_severity="CRITICAL",
        )
    )
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="FEAT-1",
            source="HUMAN_CLI",
            title="Add status endpoint",
            description="Expose status JSON",
            repo_url=str(tmp_path),
            target_files=["src/status.py"],
            labels=["type:feature"],
        )
    )

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "knowledge"),
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_pass_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        preemption_coordinator=preemption,
        telemetry_store=tel,
        circuit_breaker=TicketCircuitBreaker(CircuitBreakerConfig(), tel),
        governance_policy=GovernancePolicyEngine(),
        audit_log=audit,
        notifier=notifier,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())

    # Cycle 1: Track A feature runs FIRST and succeeds
    r1 = scheduler.run_next_ticket(graph)
    assert r1 is not None
    assert r1["ticket_id"] == "FEAT-1"
    assert r1["queue_status"] == "PR_READY"

    # Cycle 2: High-risk migrations/001.sql (CRITICAL score 75) halts at HITL, zero unapproved PRs
    r2 = scheduler.run_next_ticket(graph)
    assert r2 is not None
    assert r2["ticket_id"] == "BUG-MIG"
    assert r2["queue_status"] == "ESCALATED_HITL"
    assert r2["pr_url"] is None
    assert any(a.ticket_id == "BUG-MIG" for a in notifier.list_recent_notifications())

    # Cycle 3: Low-risk Track B bug resolves end-to-end
    r3 = scheduler.run_next_ticket(graph)
    assert r3 is not None
    assert r3["ticket_id"] == "BUG-LOW"
    assert r3["queue_status"] == "PR_READY"
    assert r3["pr_url"] == "https://github.com/dry-run/repo/pull/BUG-LOW"
