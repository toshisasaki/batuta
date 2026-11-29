import asyncio

import pytest

from batuta.execution_trace import (
    ExecutionTraceTracker,
    active_execution_trace,
    emit_node_enter,
    emit_trace_log,
)


def test_execution_trace_tracker_tracks_steps_logs_and_ring_bounds() -> None:
    tracker = ExecutionTraceTracker(max_threads=5, max_logs_per_thread=20)
    events: list[tuple[str, dict]] = []
    tracker.add_listener(lambda et, data: events.append((et, data)))

    tracker.record_progress(
        {
            "thread_id": "batuta-T-1",
            "ticket_id": "T-1",
            "title": "Fix race",
            "worker_id": "worker-1",
            "current_node": "hydrate_context",
            "status": "IN_PROGRESS",
            "rank": 1,
            "attempt": 1,
            "active": True,
            "node_enter": True,
        }
    )
    tracker.record_progress(
        {
            "thread_id": "batuta-T-1",
            "current_node": "run_coding_worker",
            "status": "IMPLEMENTING",
            "rank": 2,
            "active": True,
            "node_enter": True,
        }
    )

    for i in range(25):
        tracker.append_log("batuta-T-1", "run_coding_worker", f"line {i}", category="coding")

    detail = tracker.get_execution("batuta-T-1")
    assert detail is not None
    assert detail["active"] is True
    assert detail["current_node"] == "run_coding_worker"
    assert len(detail["logs"]) == 20
    assert detail["logs"][0]["seq"] == 6
    assert detail["logs"][-1]["seq"] == 25

    # Incremental cursor returns only newer log entries
    inc = tracker.get_execution("batuta-T-1", since_seq=23)
    assert inc is not None
    assert [entry["seq"] for entry in inc["logs"]] == [24, 25]

    # Previous step was marked completed when next step entered
    step_map = {s["node"]: s for s in detail["steps"]}
    assert step_map["hydrate_context"]["status"] == "completed"
    assert step_map["run_coding_worker"]["status"] == "running"

    # Completion marks running steps completed and removes from active list
    tracker.record_progress(
        {
            "thread_id": "batuta-T-1",
            "current_node": "completed",
            "status": "PR_READY",
            "active": False,
        }
    )
    assert tracker.list_live_executions() == []
    final = tracker.get_execution("batuta-T-1")
    assert final is not None
    assert final["active"] is False
    assert any(et == "node_progress" for et, _ in events)
    assert any(et == "execution_log" for et, _ in events)


@pytest.mark.asyncio
async def test_active_execution_trace_propagates_across_asyncio_to_thread() -> None:
    tracker = ExecutionTraceTracker()

    def _sync_worker_step() -> None:
        emit_node_enter("run_verification_gates", status="VERIFYING", rank=2, attempt=1)
        emit_trace_log("run_verification_gates", "Running gate 1/6: BUILD", category="gate")

    with active_execution_trace(tracker, "batuta-T-ASYNC"):
        await asyncio.to_thread(_sync_worker_step)

    detail = tracker.get_execution("batuta-T-ASYNC")
    assert detail is not None
    assert detail["current_node"] == "run_verification_gates"
    assert detail["logs"][0]["message"] == "Running gate 1/6: BUILD"
    assert detail["logs"][0]["category"] == "gate"


def test_workflow_captures_worker_log_gate_outputs_and_substep_trace_logs(tmp_path) -> None:
    import subprocess
    from pathlib import Path

    from batuta.gateway.model_registry import ModelRegistry
    from batuta.graph.workflow import WorkflowDependencies, WorkflowOptions, build_workflow_graph
    from batuta.knowledge.store import KnowledgeStore
    from batuta.sandbox.manager import SandboxManager
    from batuta.vcs.pr_publisher import DraftPRPublisher
    from batuta.verification.gate_runner import VerificationGateRunner
    from batuta.workers.coding_harness import HeadlessCodingHarness

    repo = Path(tmp_path) / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.dev"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    (repo / "app.py").write_text("def hi():\n    return 'ok'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    registry = ModelRegistry("src/batuta/defaults/models.yaml")
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "knowledge"),
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        dry_run_vcs=True,
    )
    graph = build_workflow_graph(
        deps,
        options=WorkflowOptions(
            enable_deliberation=False,
            enable_peer_review=False,
            enable_post_patch_policy=False,
            enable_triage_governance=False,
        ),
    )

    tracker = ExecutionTraceTracker()
    thread_id = "batuta-TRACE-1"
    state = {
        "task": {
            "ticket_id": "TRACE-1",
            "repo_url": str(repo),
            "base_branch": "main",
            "title": "Smoke trace",
            "description": "Verify step artifacts and logs",
            "target_files": ["app.py"],
            "test_commands": ["pytest -q"],
            "lint_commands": ["ruff check app.py"],
            "initial_rank": 1,
            "max_attempts": 2,
        },
        "thread_id": thread_id,
        "sandbox_id": None,
        "branch_name": "batuta/TRACE-1",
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
    with active_execution_trace(tracker, thread_id):
        final_state = graph.invoke(state, config={"configurable": {"thread_id": thread_id}})

    # Verify step artifacts populated
    assert "worker_log" in (final_state.get("patch_result") or {})
    assert "DRY_RUN" in (final_state["patch_result"]["worker_log"] or "")
    gate_results = (final_state.get("verification_report") or {}).get("gate_results") or []
    assert gate_results
    assert any(g.get("command") for g in gate_results)
    assert any("DRY_RUN" in (g.get("output_excerpt") or "") for g in gate_results)

    # Verify live sub-step trace captured nodes + coding/gate logs
    traced = tracker.get_execution(thread_id)
    assert traced is not None
    step_nodes = {s["node"] for s in traced["steps"]}
    assert {"provision_sandbox", "run_implementer", "run_verification"}.issubset(step_nodes)
    categories = {lg["category"] for lg in traced["logs"]}
    assert {"coding", "gate"}.issubset(categories)


def _init_git_ws(ws_path) -> None:
    import subprocess

    ws_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=ws_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.dev"], cwd=ws_path, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws_path, check=True)
    (ws_path / "svc.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=ws_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ws_path, check=True, capture_output=True)
    (ws_path / "svc.py").write_text("x = 42\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_executions_api_returns_step_artifacts_live_logs_and_workspace_diff(
    tmp_path,
) -> None:
    from pathlib import Path

    import httpx

    from batuta.backlog.scheduler import DualTrackScheduler
    from batuta.backlog.store import BacklogStore
    from batuta.gateway.model_registry import ModelRegistry
    from batuta.governance.audit_log import GovernanceAuditLog
    from batuta.knowledge.store import KnowledgeStore
    from batuta.mcp_server.http_server import BatutaControlHttpServer
    from batuta.mcp_server.service import BatutaControlService
    from batuta.telemetry.store import TelemetryStore
    from batuta.triage.router import TriageRouterAgent

    ws = Path(tmp_path) / "live_ws"
    await asyncio.to_thread(_init_git_ws, ws)

    class _FakeSnap:
        def __init__(self) -> None:
            self.next = ()
            self.tasks = ()
            self.values = {
                "task": {"ticket_id": "INSP-1", "title": "Inspect worker"},
                "workspace_path": str(ws),
                "branch_name": "batuta/INSP-1",
                "status": "VERIFYING",
                "current_rank": 2,
                "attempt_number": 1,
                "patch_result": {
                    "worker_adapter": "aider",
                    "modified_files": ["svc.py"],
                    "added_test_files": [],
                    "worker_log": "Applied edit to svc.py",
                    "unresolved_blockers": [],
                    "ready_for_verification": True,
                },
                "verification_report": {
                    "overall_passed": True,
                    "gate_results": [
                        {
                            "gate_name": "UNIT_TESTS",
                            "passed": True,
                            "exit_code": 0,
                            "concise_error_summary": "",
                            "command": ["pytest", "-q"],
                            "duration_ms": 120.5,
                            "output_excerpt": "1 passed in 0.12s",
                        }
                    ],
                },
            }

    class _DummyGraph:
        async def aget_state(self, config):
            return _FakeSnap()

    backlog = BacklogStore(tmp_path / "backlog.db")
    knowledge = KnowledgeStore(tmp_path / "knowledge")
    telemetry = TelemetryStore(tmp_path / "telemetry.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    registry = ModelRegistry("src/batuta/defaults/models.yaml")
    scheduler = DualTrackScheduler(
        backlog_store=backlog,
        triage_router=TriageRouterAgent(registry, dry_run=True),
    )
    service = BatutaControlService(
        graph=_DummyGraph(),
        backlog_store=backlog,
        scheduler=scheduler,
        knowledge_store=knowledge,
        telemetry_store=telemetry,
        audit_log=audit,
        worker_enabled=True,
        worker_concurrency=2,
    )
    service.record_execution_progress(
        {
            "thread_id": "batuta-INSP-1",
            "ticket_id": "INSP-1",
            "title": "Inspect worker",
            "worker_id": "worker-slot-1",
            "current_node": "run_verification",
            "status": "VERIFYING",
            "rank": 2,
            "attempt": 1,
            "workspace_path": str(ws),
            "active": True,
            "node_enter": True,
        }
    )
    service.trace_tracker.append_log(
        "batuta-INSP-1", "run_verification", "Running gate UNIT_TESTS", category="gate"
    )

    async with BatutaControlHttpServer(
        service, host="127.0.0.1", port=0, auth_token="insp-secret"
    ) as server:
        headers = {"Authorization": "Bearer insp-secret"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.bound_port}") as client:
            list_r = await client.get("/api/v1/executions", headers=headers)
            assert list_r.status_code == 200
            list_data = list_r.json()
            assert list_data["worker_pool"]["enabled"] is True
            assert list_data["executions"][0]["thread_id"] == "batuta-INSP-1"

            det_r = await client.get("/api/v1/executions/batuta-INSP-1", headers=headers)
            assert det_r.status_code == 200
            det = det_r.json()
            assert det["execution"]["logs"][0]["message"] == "Running gate UNIT_TESTS"
            assert det["artifacts"]["patch_result"]["worker_log"] == "Applied edit to svc.py"
            assert (
                det["artifacts"]["verification_report"]["gate_results"][0]["output_excerpt"]
                == "1 passed in 0.12s"
            )

            diff_r = await client.get("/api/v1/executions/batuta-INSP-1/diff", headers=headers)
            assert diff_r.status_code == 200
            diff_data = diff_r.json()
            assert diff_data["source"] == "live_workspace"
            assert "svc.py" in diff_data["changed_files"]
            assert "+x = 42" in diff_data["git_diff"]
