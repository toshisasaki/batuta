import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.notifications import InterruptNotifier
from batuta.governance.policies import GovernancePolicyEngine
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.schemas import KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.http_server import BatutaControlHttpServer
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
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


@pytest.mark.asyncio
async def test_http_server_serves_pwa_shell_and_enforces_bearer_auth_on_control_apis(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "tel.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    kstore.entries["SUS-1"] = KnowledgeEntry(
        entry_id="SUS-1",
        category="INVARIANT",
        target_files=["src/a.py"],
        content="Suspect invariant",
        state="SUSPECT",
    )
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_pass_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel,
        audit_log=audit,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    svc = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True)),
        knowledge_store=kstore,
        telemetry_store=tel,
        audit_log=audit,
    )

    async with BatutaControlHttpServer(svc, port=0, auth_token="secret-tok") as srv:
        assert srv.bound_port is not None
        base = f"http://127.0.0.1:{srv.bound_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            assert (await client.get("/")).status_code == 200
            manifest = await client.get("/manifest.webmanifest")
            assert manifest.status_code == 200
            manifest_json = manifest.json()
            assert manifest_json["short_name"] == "Batuta"
            assert any(ic.get("src") == "/icon.svg" for ic in manifest_json.get("icons", []))
            icon_resp = await client.get("/icon.svg")
            assert icon_resp.status_code == 200
            assert "image/svg+xml" in icon_resp.headers["content-type"]
            assert "<svg" in icon_resp.text
            sw = await client.get("/sw.js")
            assert sw.status_code == 200
            assert "notificationclick" in sw.text

            # Unauthenticated control APIs -> 401
            assert (await client.get("/api/v1/approvals")).status_code == 401
            assert (await client.get("/api/v1/overview")).status_code == 401
            assert (
                await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            ).status_code == 401

            # Authenticated control APIs -> 200
            auth = {"Authorization": "Bearer secret-tok"}
            overview_resp = await client.get("/api/v1/overview", headers=auth)
            assert overview_resp.status_code == 200
            ov = overview_resp.json()
            assert ov["knowledge_review_count"] == 1
            assert ov["pending_approvals_count"] == 0
            assert "server_version" in ov
            assert (await client.get("/api/v1/approvals", headers=auth)).status_code == 200
            assert (await client.get("/api/v1/telemetry/summary", headers=auth)).status_code == 200
            feat = await client.post(
                "/api/v1/features",
                headers=auth,
                json={
                    "title": "Mobile feature",
                    "spec": "Add dark mode",
                    "target_files": ["src/ui.py"],
                },
            )
            assert feat.status_code == 200
            assert feat.json()["ticket"]["track"] == "TRACK_A_FEATURE"

            rev = await client.post(
                "/api/v1/knowledge/SUS-1/review",
                headers=auth,
                json={"action": "VALIDATE", "reviewer_identity": "dev@org"},
            )
            assert rev.status_code == 200
            assert kstore.entries["SUS-1"].state == "ACTIVE"

            mcp_resp = await client.post(
                "/mcp",
                headers=auth,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert mcp_resp.status_code == 200


@pytest.mark.asyncio
async def test_mobile_dashboard_remote_hitl_approval_end_to_end(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "tel.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    notifier = InterruptNotifier()
    policy = GovernancePolicyEngine()
    # Force post-patch policy trigger on benign target file to exercise POST_PATCH_POLICY gate
    policy.evaluate_post_patch_diff = lambda mod, diff: [
        "High-impact SQL/schema DDL detected in diff: ALTER TABLE"
    ]  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=_pass_gate_runner(registry),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel,
        governance_policy=policy,
        audit_log=audit,
        notifier=notifier,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    init_state: BatutaWorkflowState = {
        "task": {
            "ticket_id": "T-MOB-1",
            "repo_url": str(tmp_path),
            "base_branch": "main",
            "title": "Add column index",
            "description": "Modify repository module",
            "target_files": ["src/repo.py"],
            "test_commands": ["pytest -q"],
            "lint_commands": ["ruff check ."],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": "batuta-T-MOB-1",
        "sandbox_id": None,
        "branch_name": "batuta/T-MOB-1",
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
    paused = graph.invoke(init_state, config={"configurable": {"thread_id": "batuta-T-MOB-1"}})
    assert "__interrupt__" in paused
    assert paused["hitl_stage"] == "POST_PATCH_POLICY"
    assert len(notifier.list_recent_notifications()) == 1

    svc = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True)),
        knowledge_store=kstore,
        telemetry_store=tel,
        audit_log=audit,
        notifier=notifier,
    )
    svc.register_thread("batuta-T-MOB-1")

    async with BatutaControlHttpServer(svc, port=0, auth_token="mob-tok") as srv:
        assert srv.bound_port is not None
        auth = {"Authorization": "Bearer mob-tok"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{srv.bound_port}") as client:
            card = await client.get("/api/v1/interrupts/batuta-T-MOB-1", headers=auth)
            assert card.status_code == 200
            assert card.json()["payload"]["ticket_id"] == "T-MOB-1"

            decide = await client.post(
                "/api/v1/approvals/batuta-T-MOB-1/decide",
                headers=auth,
                json={"action": "APPROVE", "reviewer_identity": "mobile@ops"},
            )
            assert decide.status_code == 200
            body = decide.json()
            assert body["pr_url"] == "https://github.com/dry-run/repo/pull/T-MOB-1"
            assert body["status"] == "RETROSPECTIVE_COMPLETE"
            assert body["attestation_sha256"] is not None
