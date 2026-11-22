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
