import asyncio
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.dashboard import load_static_asset
from batuta.gateway.model_registry import ModelRegistry
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.policies import GovernancePolicyEngine
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.http_server import BatutaControlHttpServer
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.diff_validator import DiffSpecValidator
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


@pytest.mark.asyncio
async def test_pwa_html_escapes_untrusted_fields_and_exposes_audit_diff_bundle(
    tmp_path: Path, monkeypatch
) -> None:
    # 1. Verify XSS hardening in index.html
    html_bytes, _ = load_static_asset("index.html")
    html_text = html_bytes.decode("utf-8")
    assert "function esc(" in html_text
    assert "${p.trigger_reason}" not in html_text
    assert "${e.content}" not in html_text
    assert "esc(p.trigger_reason)" in html_text
    assert "esc(e.content)" in html_text
    assert "Inspect Diff" in html_text
    assert "Backlog &amp; Workers" in html_text

    # 2. Verify git_diff is snapshotted before sandbox cleanup and exposed via audit-bundle API
    sample_diff = "diff --git a/src/app.py b/src/app.py\n@@ -1,1 +1,2 @@\n+print('safe')\n"
    monkeypatch.setattr(
        DiffSpecValidator,
        "extract_workspace_diff",
        staticmethod(lambda ws, max_chars=24000: sample_diff),
    )

    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "tel.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    policy = GovernancePolicyEngine()
    policy.evaluate_post_patch_diff = lambda mod, diff: ["Schema migration detected in diff"]  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel,
        governance_policy=policy,
        audit_log=audit,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    thread_id = "batuta-DIFF-1"
    state: BatutaWorkflowState = {
        "task": {
            "ticket_id": "DIFF-1",
            "repo_url": str(tmp_path),
            "base_branch": "main",
            "title": "Test diff snapshot",
            "description": "Verify diff snapshot survives cleanup",
            "target_files": ["src/app.py"],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": thread_id,
        "sandbox_id": None,
        "branch_name": "batuta/DIFF-1",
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
    paused = graph.invoke(state, config={"configurable": {"thread_id": thread_id}})
    assert "__interrupt__" in paused

    svc = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True)),
        knowledge_store=kstore,
        telemetry_store=tel,
        audit_log=audit,
    )
    svc.register_thread(thread_id)

    # 3. Verify live pub/sub event bus receives feature_injected events
    sub_q = svc.subscribe_events()
    try:
        async with BatutaControlHttpServer(svc, port=0, auth_token="tok-123") as srv:
            assert srv.bound_port is not None
            base = f"http://127.0.0.1:{srv.bound_port}"
            auth = {"Authorization": "Bearer tok-123"}
            async with httpx.AsyncClient(base_url=base) as client:
                bundle_resp = await client.get("/api/v1/tickets/DIFF-1/audit-bundle", headers=auth)
                assert bundle_resp.status_code == 200
                bundle = bundle_resp.json()
                assert bundle["git_diff"] == sample_diff

                # Snapshot SSE mode (?once=1) returns immediately with initial events
                sse_resp = await client.get("/sse?once=1", headers=auth)
                assert sse_resp.status_code == 200
                assert "event: endpoint" in sse_resp.text
                assert "event: hitl_interrupt" in sse_resp.text

                # Injecting a feature publishes to live SSE subscribers
                feat_resp = await client.post(
                    "/api/v1/features",
                    headers=auth,
                    json={
                        "title": "SSE live feature",
                        "spec": "Broadcast over SSE",
                        "target_files": ["src/app.py"],
                    },
                )
                assert feat_resp.status_code == 200
                evt = await asyncio.wait_for(sub_q.get(), timeout=2.0)
                assert evt["event"] == "feature_injected"
                assert evt["data"]["ticket"]["title"] == "SSE live feature"
    finally:
        svc.unsubscribe_events(sub_q)


@pytest.mark.asyncio
async def test_pwa_cookie_auth_secure_proxy_flag_sw_bypass_and_telemetry_role_table(
    tmp_path: Path,
) -> None:
    html_bytes, _ = load_static_asset("index.html")
    html_text = html_bytes.decode("utf-8")
    assert "/api/v1/auth/session" in html_text
    assert "/api/v1/auth/logout" in html_text
    assert 'credentials: "same-origin"' in html_text
    assert "event: worker_cycle_complete" in html_text
    assert "by_agent_role" in html_text
    assert "sseStatus" in html_text
    assert "batuta_token" not in html_text
    assert "&quot;" in html_text
    assert "&#39;" in html_text
    assert "readJsonSafe" in html_text
    for ux_marker in (
        "authGate",
        "toggleTheme",
        "confirmOrRun",
        "showToast",
        "copyDiffText",
        "backlogSearch",
        "knowledgeSearch",
        "active_workers",
        "worker_pool",
        "unresolved_blockers",
        "failure_diagnostics",
        "re_interrupted",
        "liveExecBanner",
        "decisionHistoryHost",
        "workerInspectorHost",
        "inspectExecution",
        "toggleInspectorSplit",
        "renderStepArtifacts",
        "refreshLiveDiff",
        "event: node_progress",
        "event: execution_log",
        "renderWorkflowStepper",
        "/api/v1/executions",
        "/api/v1/decisions",
        "/api/v1/overview",
        "/icon.svg",
    ):
        assert ux_marker in html_text

    sw_bytes, _ = load_static_asset("sw.js")
    sw_text = sw_bytes.decode("utf-8")
    assert "batuta-pwa-v3" in sw_text
    assert "/icon.svg" in sw_text
    assert "resp && resp.ok" in sw_text
    assert "url.origin !== self.location.origin" in sw_text
    assert '"/sse"' in sw_text
    assert '"/mcp"' in sw_text
    assert '"/webhooks/"' in sw_text
    assert "caches.delete" in sw_text

    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "b.db")
    tel = TelemetryStore(tmp_path / "t.db")
    audit = GovernanceAuditLog(tmp_path / "a.db")
    kstore = KnowledgeStore(tmp_path / "k")
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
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

    async with BatutaControlHttpServer(svc, port=0, auth_token="cookie-secret") as srv:
        assert srv.bound_port is not None
        base = f"http://127.0.0.1:{srv.bound_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            r_login = await client.post(
                "/api/v1/auth/session",
                headers={"X-Forwarded-Proto": "https"},
                json={"token": "cookie-secret"},
            )
            assert r_login.status_code == 200
            sc = r_login.headers.get("set-cookie", "")
            assert "HttpOnly" in sc
            assert "SameSite=Strict" in sc
            assert "; Secure" in sc

            r_logout = await client.post(
                "/api/v1/auth/logout",
                headers={"X-Forwarded-Proto": "https"},
            )
            assert r_logout.status_code == 200
            sc_out = r_logout.headers.get("set-cookie", "")
            assert "Max-Age=0" in sc_out
            assert "; Secure" in sc_out


@pytest.mark.asyncio
async def test_decisions_history_and_live_node_progress_endpoints(tmp_path: Path) -> None:
    from batuta.backlog.scheduler import DualTrackScheduler
    from batuta.backlog.store import BacklogStore
    from batuta.gateway.model_registry import ModelRegistry
    from batuta.governance.audit_log import GovernanceAuditLog
    from batuta.knowledge.store import KnowledgeStore
    from batuta.mcp_server.http_server import BatutaControlHttpServer
    from batuta.mcp_server.service import BatutaControlService
    from batuta.telemetry.store import TelemetryStore
    from batuta.triage.router import TriageRouterAgent

    backlog_store = BacklogStore(tmp_path / "backlog.db")
    knowledge_store = KnowledgeStore(tmp_path / "knowledge")
    telemetry_store = TelemetryStore(tmp_path / "telemetry.db")
    audit_log = GovernanceAuditLog(tmp_path / "audit.db")
    registry = ModelRegistry("src/batuta/defaults/models.yaml")
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=TriageRouterAgent(registry, dry_run=True),
    )

    class _DummyGraph:
        def get_state(self, config):
            return None

    audit_log.record_decision(
        thread_id="batuta-T-HIST-1",
        ticket_id="T-HIST-1",
        hitl_stage="POST_PATCH_POLICY",
        decision="APPROVE",
        reviewer_identity="alice@example.com",
        revision_instructions="Looks clean",
    )

    service = BatutaControlService(
        graph=_DummyGraph(),
        backlog_store=backlog_store,
        scheduler=scheduler,
        knowledge_store=knowledge_store,
        telemetry_store=telemetry_store,
        audit_log=audit_log,
        worker_enabled=True,
        worker_concurrency=2,
    )
    service.record_execution_progress(
        {
            "thread_id": "batuta-T-LIVE-1",
            "ticket_id": "T-LIVE-1",
            "title": "Fix race condition",
            "track": "TRACK_B_BUG",
            "worker_id": "worker-1",
            "current_node": "run_coding_worker",
            "status": "IMPLEMENTING",
            "rank": 2,
            "attempt": 1,
            "active": True,
        }
    )

    async with BatutaControlHttpServer(
        service, host="127.0.0.1", port=0, auth_token="hist-secret"
    ) as server:
        headers = {"Authorization": "Bearer hist-secret"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.bound_port}") as client:
            dec_resp = await client.get("/api/v1/decisions", headers=headers)
            assert dec_resp.status_code == 200
            dec_data = dec_resp.json()
            assert dec_data["total"] == 1
            assert dec_data["decisions"][0]["reviewer_identity"] == "alice@example.com"
            assert dec_data["decisions"][0]["decision"] == "APPROVE"
            assert dec_data["decisions"][0]["ticket_id"] == "T-HIST-1"

            act_resp = await client.get("/api/v1/activity", headers=headers)
            assert act_resp.status_code == 200
            act_data = act_resp.json()
            assert act_data["worker_pool"] == {"enabled": True, "concurrency": 2}
            assert len(act_data["live_executions"]) == 1
            assert act_data["live_executions"][0]["current_node"] == "run_coding_worker"
            assert act_data["live_executions"][0]["rank"] == 2
            assert len(act_data["recent_activity"]) == 1

            ov_resp = await client.get("/api/v1/overview", headers=headers)
            assert ov_resp.status_code == 200
            ov = ov_resp.json()
            assert len(ov["live_executions"]) == 1
            assert ov["worker_pool"]["enabled"] is True


@pytest.mark.asyncio
async def test_phase_artifact_store_all_tickets_endpoint_and_enriched_audit_bundle(
    tmp_path: Path,
) -> None:
    from batuta.artifacts import TicketArtifactStore
    from batuta.triage.schemas import IncomingWorkItem

    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "tel.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    art_store = TicketArtifactStore(tmp_path / "artifacts")
    registry = ModelRegistry("config/models.yaml")

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel,
        audit_log=audit,
        artifact_store=art_store,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    scheduler = DualTrackScheduler(
        backlog, TriageRouterAgent(registry, dry_run=True), artifact_store=art_store
    )

    # Empty target_files must remain [] in initial state so ingest_task auto-discovers files
    ticket, _ = scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="FEAT-ART1",
            source="HUMAN_CLI",
            title="Inspectable feature",
            description="Generate full phase artifacts",
            repo_url=str(tmp_path),
            target_files=[],
            labels=["type:feature"],
        )
    )
    init_state = scheduler._build_initial_state(ticket)
    assert init_state["task"]["target_files"] == []

    # Simulate a failed ticket with partial deliberation turn + run_error artifact on disk
    art_store.record_deliberation_turn(
        "FEAT-ART1",
        turn_number=1,
        speaker="LEAD_ARCHITECT",
        payload={
            "turn_number": 1,
            "round_number": 1,
            "speaker": "LEAD_ARCHITECT",
            "summary": "Draft",
        },
    )
    art_store.record_error("FEAT-ART1", phase="run_deliberation", error_message="boom", attempt=1)
    backlog.update_status("FEAT-ART1", "FAILED")

    svc = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=scheduler,
        knowledge_store=kstore,
        telemetry_store=tel,
        audit_log=audit,
        repo_path=str(tmp_path),
        artifact_store=art_store,
    )

    async with BatutaControlHttpServer(svc, port=0, auth_token="art-tok") as srv:
        headers = {"Authorization": "Bearer art-tok"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{srv.bound_port}") as client:
            # /api/v1/tickets returns FAILED tickets too (unlike queue-only /api/v1/backlog)
            t_resp = await client.get("/api/v1/tickets", headers=headers)
            assert t_resp.status_code == 200
            t_data = t_resp.json()
            assert t_data["total"] == 1
            assert t_data["tickets"][0]["ticket_id"] == "FEAT-ART1"
            assert t_data["tickets"][0]["status"] == "FAILED"
            assert t_data["tickets"][0]["artifact_files_count"] >= 2
            assert "boom" in t_data["tickets"][0]["last_error"]

            # Enriched audit-bundle surfaces partial deliberation turns + run_error + disk_artifacts
            b_resp = await client.get("/api/v1/tickets/FEAT-ART1/audit-bundle", headers=headers)
            assert b_resp.status_code == 200
            bundle = b_resp.json()
            assert bundle["run_error"]["error"] == "boom"
            assert bundle["deliberation_result"]["partial"] is True
            assert len(bundle["deliberation_result"]["transcript"]) == 1
            assert len(bundle["disk_artifacts"]["files"]) >= 2

            # inject_priority_feature propagates repo_path
            inj = await client.post(
                "/api/v1/features",
                headers=headers,
                json={"title": "Repo propagated", "spec": "Uses server --repo"},
            )
            assert inj.status_code == 200
            assert inj.json()["ticket"]["repo_url"] == str(tmp_path)

    # Verify index.html aligns pipeline stepper with real LangGraph node names & exposes artifact UI
    html_text = load_static_asset("index.html")[0].decode("utf-8")
    for marker in (
        "triage_governance_gate",
        "run_implementer",
        "run_verification",
        "/api/v1/tickets",
        "renderArtifactBundleHtml",
        "Inspect Artifacts",
    ):
        assert marker in html_text
