from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from batuta.backlog.scheduler import DualTrackScheduler, PreemptionCoordinator
from batuta.backlog.store import BacklogStore
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import WorkflowDependencies, WorkflowOptions, build_workflow_graph

_PREEMPT_OPTS = WorkflowOptions(
    enable_telemetry_and_breakers=False,
    enable_post_patch_policy=False,
)
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import SandboxManager
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import GateCheckResult, VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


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


def test_track_a_feature_preempts_in_progress_track_b_without_losing_deliberation_state(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    knowledge_store = KnowledgeStore(tmp_path / "knowledge")
    backlog_store = BacklogStore(tmp_path / "backlog.db")
    preemption = PreemptionCoordinator(backlog_store)
    triage_router = TriageRouterAgent(registry, dry_run=True)
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=triage_router,
        preemption=preemption,
    )

    # Enqueue a Track B bug first
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="BUG-PREEMPT",
            source="AUTONOMOUS_SCANNER",
            title="Fix minor cache leak",
            description="Clear stale cache entries",
            repo_url=str(tmp_path),
            target_files=["src/cache.py"],
            labels=["type:bug", "agent:queued"],
            finding_category="BUG",
            finding_severity="HIGH",
        )
    )

    orch = BatutaGroupChatOrchestrator(registry, dry_run=True)
    orig_debate = orch.run_debate
    deliberation_counts: dict[str, int] = {}

    def tracked_debate(**kw):
        tid = kw["ticket_id"]
        deliberation_counts[tid] = deliberation_counts.get(tid, 0) + 1
        res = orig_debate(**kw)
        # Right after Track B finishes deliberation, inject a priority Track A feature!
        if tid == "BUG-PREEMPT" and deliberation_counts[tid] == 1:
            scheduler.submit_work_item(
                IncomingWorkItem(
                    ticket_id="FEAT-URGENT",
                    source="HUMAN_CLI",
                    title="Add urgent customer webhook",
                    description="Human-requested feature preempting Track B",
                    repo_url=str(tmp_path),
                    target_files=["src/webhook.py"],
                    labels=["type:feature"],
                )
            )
        return res

    orch.run_debate = tracked_debate  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_passing_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        deliberation_orchestrator=orch,
        preemption_coordinator=preemption,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver(), options=_PREEMPT_OPTS)

    # Cycle 1: Track B starts, completes deliberation, then pauses cleanly before provision_sandbox
    out_1 = scheduler.run_next_ticket(graph)
    assert out_1 is not None
    assert out_1["ticket_id"] == "BUG-PREEMPT"
    assert out_1["queue_status"] == "PAUSED_PREEMPTED"
    assert deliberation_counts["BUG-PREEMPT"] == 1
    assert sandbox_mgr._active_sessions == {}

    # Cycle 2: Track A executes FIRST and reaches PR_READY
    out_2 = scheduler.run_next_ticket(graph)
    assert out_2 is not None
    assert out_2["ticket_id"] == "FEAT-URGENT"
    assert out_2["track"] == "TRACK_A_FEATURE"
    assert out_2["queue_status"] == "PR_READY"
    assert out_2["pr_url"] == "https://github.com/dry-run/repo/pull/FEAT-URGENT"

    # Cycle 3: Track B resumes from exact checkpoint WITHOUT re-running run_deliberation
    out_3 = scheduler.run_next_ticket(graph)
    assert out_3 is not None
    assert out_3["ticket_id"] == "BUG-PREEMPT"
    assert out_3["resumed_from_preemption"] is True
    assert out_3["queue_status"] == "PR_READY"
    assert out_3["pr_url"] == "https://github.com/dry-run/repo/pull/BUG-PREEMPT"
    assert deliberation_counts["BUG-PREEMPT"] == 1


def test_triage_sensitive_module_governance_interrupt(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "knowledge"),
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_passing_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver(), options=_PREEMPT_OPTS)
    config = {"configurable": {"thread_id": "batuta-GOV-AUTH"}}

    init_state: BatutaWorkflowState = {
        "task": {
            "ticket_id": "GOV-AUTH",
            "repo_url": str(tmp_path),
            "base_branch": "main",
            "title": "Rotate JWT signing key",
            "description": "Update token verifier",
            "target_files": ["src/auth/tokens.py"],
            "test_commands": ["pytest -q"],
            "lint_commands": ["ruff check ."],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": "batuta-GOV-AUTH",
        "sandbox_id": None,
        "branch_name": "batuta/GOV-AUTH",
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
        "requires_triage_hitl": True,
        "triage_approved": False,
    }

    interrupted = graph.invoke(init_state, config=config)
    assert "__interrupt__" in interrupted
    assert (
        interrupted["deliberation_result"] is None if "deliberation_result" in interrupted else True
    )
    assert interrupted["sandbox_id"] is None

    resumed = graph.invoke(
        Command(
            resume={
                "thread_id": "batuta-GOV-AUTH",
                "decision": "APPROVE",
                "reviewer_identity": "sec@lead",
            }
        ),
        config=config,
    )
    assert resumed["triage_approved"] is True
    assert resumed["pr_url"] == "https://github.com/dry-run/repo/pull/GOV-AUTH"
    assert resumed["status"] == "RETROSPECTIVE_COMPLETE"


def test_preemption_at_peer_review_reprovisions_destroyed_sandbox_cleanly(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    knowledge_store = KnowledgeStore(tmp_path / "knowledge_pr")
    backlog_store = BacklogStore(tmp_path / "backlog_pr.db")
    preemption = PreemptionCoordinator(backlog_store)
    triage_router = TriageRouterAgent(registry, dry_run=True)
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=triage_router,
        preemption=preemption,
    )

    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="BUG-PR-PREEMPT",
            source="AUTONOMOUS_SCANNER",
            title="Fix retry loop",
            description="Prevent stale retry counter",
            repo_url=str(tmp_path),
            target_files=["src/retry.py"],
            labels=["type:bug", "agent:queued"],
            finding_category="BUG",
            finding_severity="HIGH",
        )
    )

    gate_runner = _passing_gate_runner(registry)
    orig_run = gate_runner.run_in_sandbox
    injected = {"done": False}

    def run_then_inject_track_a(**kw):
        res = orig_run(**kw)
        if kw["ticket_id"] == "BUG-PR-PREEMPT" and not injected["done"]:
            injected["done"] = True
            scheduler.submit_work_item(
                IncomingWorkItem(
                    ticket_id="FEAT-PR-URGENT",
                    source="HUMAN_CLI",
                    title="Urgent customer fix",
                    description="Preempt Track B right before run_peer_review",
                    repo_url=str(tmp_path),
                    target_files=["src/api.py"],
                    labels=["type:feature"],
                )
            )
        return res

    gate_runner.run_in_sandbox = run_then_inject_track_a  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=gate_runner,
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        preemption_coordinator=preemption,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver(), options=_PREEMPT_OPTS)

    # 1. Track B preempts at run_peer_review and destroys its sandbox
    out_1 = scheduler.run_next_ticket(graph)
    assert out_1 is not None
    assert out_1["ticket_id"] == "BUG-PR-PREEMPT"
    assert out_1["queue_status"] == "PAUSED_PREEMPTED"
    assert sandbox_mgr._active_sessions == {}

    # 2. Track A runs first to completion
    out_2 = scheduler.run_next_ticket(graph)
    assert out_2 is not None
    assert out_2["ticket_id"] == "FEAT-PR-URGENT"
    assert out_2["queue_status"] == "PR_READY"

    # 3. Track B resumes cleanly, detects destroyed sandbox in run_peer_review, re-provisions, and succeeds
    out_3 = scheduler.run_next_ticket(graph)
    assert out_3 is not None
    assert out_3["ticket_id"] == "BUG-PR-PREEMPT"
    assert out_3["resumed_from_preemption"] is True
    assert out_3["queue_status"] == "PR_READY"
    assert out_3["pr_url"] == "https://github.com/dry-run/repo/pull/BUG-PR-PREEMPT"
