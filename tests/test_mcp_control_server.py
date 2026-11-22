import json

from langgraph.checkpoint.memory import MemorySaver

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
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
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.protocol import McpJsonRpcHandler
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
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


def _gate_runner(registry: ModelRegistry, *, fail_gitleaks: bool = False) -> VerificationGateRunner:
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
        return runner.evaluate_gates(
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            current_rank=current_rank,
            model_routing=_routing(1),
            executor=lambda gate: GateCheckResult(
                gate_name=gate,
                passed=not (fail_gitleaks and gate == "GITLEAKS_SECRETS"),
                exit_code=1 if (fail_gitleaks and gate == "GITLEAKS_SECRETS") else 0,
                concise_error_summary="Secret leaked"
                if (fail_gitleaks and gate == "GITLEAKS_SECRETS")
                else "",
            ),
        )

    runner.run_in_sandbox = _run  # type: ignore[method-assign]
    return runner


def _make_breaking_delib(ticket_id: str) -> DeliberationResult:
    spec = ImplementationSpec(
        model_routing=_routing(),
        spec_id=f"SPEC-{ticket_id}",
        ticket_id=ticket_id,
        architectural_summary="Breaking public API v2 update",
        file_plans=[
            FileModificationPlan(
                file_path="src/api.py", action="MODIFY", responsibilities="Update endpoint"
            )
        ],
        step_by_step_instructions=["Update src/api.py"],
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
                target_file="tests/test_api.py",
                given_preconditions="clean",
                when_action="call v2",
                then_expected_outcome="200 OK",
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
        standards_compliance_notes="Approved",
    )
    return DeliberationResult(
        ticket_id=ticket_id,
        converged=True,
        turns_used=3,
        implementation_spec=spec,
        test_plan=tp,
        audit_verdict=av,
        requires_breaking_change_hitl=True,
    )


def _base_state(ticket_id: str, repo_url: str) -> BatutaWorkflowState:
    return {
        "task": {
            "ticket_id": ticket_id,
            "repo_url": repo_url,
            "base_branch": "main",
            "title": "MCP test ticket",
            "description": "Test MCP control server",
            "target_files": ["src/api.py"],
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


def test_mcp_jsonrpc_initialize_list_and_read_all_resources_and_tools(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "telemetry.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    scheduler = DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True))

    orch = BatutaGroupChatOrchestrator(registry, dry_run=True)
    orch.run_debate = lambda **kw: _make_breaking_delib(kw["ticket_id"])  # type: ignore[method-assign]
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        deliberation_orchestrator=orch,
        telemetry_store=tel,
        audit_log=audit,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    graph.invoke(
        _base_state("T-MCP-1", str(tmp_path)),
        config={"configurable": {"thread_id": "batuta-T-MCP-1"}},
    )

    service = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=scheduler,
        knowledge_store=kstore,
        telemetry_store=tel,
        audit_log=audit,
    )
    service.register_thread("batuta-T-MCP-1")
    rpc = McpJsonRpcHandler(service)

    init_resp = rpc.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "batuta-mcp-control"

    tools_resp = rpc.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert tools_resp is not None
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert tool_names == {
        "list_pending_approvals",
        "get_interrupt_context",
        "submit_human_decision",
        "inject_priority_feature",
        "pause_or_preempt_worker",
        "review_knowledge_entry",
    }

    for uri in (
        "workflow://threads/active",
        "workflow://interrupts/pending",
        "workflow://backlog/queue",
        "workflow://tickets/T-MCP-1/audit-bundle",
        "knowledge://store/status",
    ):
        r = rpc.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": uri}}
        )
        assert r is not None
        parsed = json.loads(r["result"]["contents"][0]["text"])
        assert parsed["uri"] == uri

    for modality in ("cli", "mobile", "voice"):
        p = rpc.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "prompts/get",
                "params": {
                    "name": "present_hitl_interrupt",
                    "arguments": {"thread_id": "batuta-T-MCP-1", "modality": modality},
                },
            }
        )
        assert p is not None
        assert len(p["result"]["messages"]) == 2
        assert "T-MCP-1" in p["result"]["messages"][1]["content"]["text"]


def test_mcp_submit_human_decision_resumes_breaking_change_and_blocks_unsafe_bypass(tmp_path):
    registry = ModelRegistry("config/models.yaml")

    # Subtest A: Legitimate APPROVE on BREAKING_CHANGE resumes cleanly to PR_READY with attestation
    backlog_a = BacklogStore(tmp_path / "backlog_a.db")
    tel_a = TelemetryStore(tmp_path / "tel_a.db")
    audit_a = GovernanceAuditLog(tmp_path / "audit_a.db")
    kstore_a = KnowledgeStore(tmp_path / "k_a")
    orch_a = BatutaGroupChatOrchestrator(registry, dry_run=True)
    orch_a.run_debate = lambda **kw: _make_breaking_delib(kw["ticket_id"])  # type: ignore[method-assign]
    deps_a = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore_a,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        deliberation_orchestrator=orch_a,
        telemetry_store=tel_a,
        audit_log=audit_a,
    )
    graph_a = build_workflow_graph(deps_a, checkpointer=MemorySaver())
    graph_a.invoke(
        _base_state("T-BRK-OK", str(tmp_path)),
        config={"configurable": {"thread_id": "batuta-T-BRK-OK"}},
    )
    svc_a = BatutaControlService(
        graph=graph_a,
        backlog_store=backlog_a,
        scheduler=DualTrackScheduler(backlog_a, TriageRouterAgent(registry, dry_run=True)),
        knowledge_store=kstore_a,
        telemetry_store=tel_a,
        audit_log=audit_a,
    )
    svc_a.register_thread("batuta-T-BRK-OK")
    pending = svc_a.call_tool("list_pending_approvals", {})["pending_approvals"]
    assert len(pending) == 1
    assert pending[0]["ticket_id"] == "T-BRK-OK"

    res_a = svc_a.call_tool(
        "submit_human_decision",
        {
            "thread_id": "batuta-T-BRK-OK",
            "action": "APPROVE",
            "reviewer_identity": "cto@org",
        },
    )
    assert res_a["pr_url"] == "https://github.com/dry-run/repo/pull/T-BRK-OK"
    assert res_a["attestation_sha256"] is not None
    assert len(audit_a.list_events("T-BRK-OK")) == 1

    # Subtest B: Immutable Safety Gate — APPROVE on GITLEAKS_SECRETS failure NEVER publishes PR
    backlog_b = BacklogStore(tmp_path / "backlog_b.db")
    tel_b = TelemetryStore(tmp_path / "tel_b.db")
    audit_b = GovernanceAuditLog(tmp_path / "audit_b.db")
    kstore_b = KnowledgeStore(tmp_path / "k_b")
    pub_b = DraftPRPublisher()
    publish_called = False

    def fail_if_publish(*args, **kwargs):
        nonlocal publish_called
        publish_called = True
        return "unexpected"

    pub_b.publish = fail_if_publish  # type: ignore[method-assign]
    deps_b = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore_b,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_gate_runner(registry, fail_gitleaks=True),
        pr_publisher=pub_b,
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel_b,
        audit_log=audit_b,
    )
    graph_b = build_workflow_graph(deps_b, checkpointer=MemorySaver())
    graph_b.invoke(
        _base_state("T-SEC-BLOCK", str(tmp_path)),
        config={"configurable": {"thread_id": "batuta-T-SEC-BLOCK"}},
    )
    svc_b = BatutaControlService(
        graph=graph_b,
        backlog_store=backlog_b,
        scheduler=DualTrackScheduler(backlog_b, TriageRouterAgent(registry, dry_run=True)),
        knowledge_store=kstore_b,
        telemetry_store=tel_b,
        audit_log=audit_b,
    )
    svc_b.register_thread("batuta-T-SEC-BLOCK")
    res_b = svc_b.call_tool(
        "submit_human_decision",
        {
            "thread_id": "batuta-T-SEC-BLOCK",
            "action": "APPROVE",
            "reviewer_identity": "rogue@org",
        },
    )
    assert res_b["pr_url"] is None
    assert publish_called is False
