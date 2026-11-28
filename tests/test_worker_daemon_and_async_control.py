from pathlib import Path

import pytest

from batuta.backlog.scheduler import DualTrackScheduler, run_worker_loop
from batuta.backlog.store import BacklogStore
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.gateway.model_registry import ModelRegistry
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.circuit_breaker import TicketCircuitBreaker
from batuta.governance.config import CircuitBreakerConfig, HitlPoliciesConfig
from batuta.governance.policies import GovernancePolicyEngine
from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _build_env(tmp_path: Path):
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    telemetry = TelemetryStore(tmp_path / "telemetry.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    scheduler = DualTrackScheduler(
        backlog_store=backlog,
        triage_router=TriageRouterAgent(registry, dry_run=True),
    )
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        deliberation_orchestrator=BatutaGroupChatOrchestrator(registry, dry_run=True),
        peer_reviewer=PostImplementationPeerReviewer(registry, dry_run=True),
        telemetry_store=telemetry,
        circuit_breaker=TicketCircuitBreaker(CircuitBreakerConfig(), telemetry),
        governance_policy=GovernancePolicyEngine(HitlPoliciesConfig()),
        audit_log=audit,
    )
    graph = build_workflow_graph(deps, checkpointer=SqliteCheckpointSaver(tmp_path / "cp.db"))
    service = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=scheduler,
        knowledge_store=kstore,
        telemetry_store=telemetry,
        audit_log=audit,
    )
    return backlog, scheduler, telemetry, graph, service


def test_inject_priority_feature_persists_custom_priority_to_sqlite(tmp_path: Path) -> None:
    backlog, _, _, _, service = _build_env(tmp_path)
    out = service.call_tool(
        "inject_priority_feature",
        {
            "ticket_id": "FEAT-PRIO-98",
            "title": "Urgent feature",
            "spec": "Add urgent health endpoint",
            "target_files": ["src/a.py"],
            "priority": 98,
        },
    )
    assert out["ticket"]["priority_score"] == 98

    fresh = BacklogStore(backlog.db_path).get_ticket("FEAT-PRIO-98")
    assert fresh is not None
    assert fresh.priority_score == 98
    assert len(BacklogStore(backlog.db_path).list_tickets(status="QUEUED")) == 1


@pytest.mark.asyncio
async def test_continuous_worker_loop_processes_injected_features_with_telemetry(
    tmp_path: Path,
) -> None:
    backlog, scheduler, telemetry, graph, _ = _build_env(tmp_path)

    for idx in (1, 2):
        scheduler.submit_work_item(
            IncomingWorkItem(
                ticket_id=f"FEAT-LOOP-{idx}",
                source="HUMAN_CLI",
                title=f"Loop feature {idx}",
                description=f"Implement loop feature {idx}",
                repo_url=str(tmp_path),
                target_files=[f"src/mod_{idx}.py"],
                labels=["type:feature"],
            )
        )

    outcomes = await run_worker_loop(scheduler, graph, poll_interval=0.01, max_cycles=2)
    assert len(outcomes) == 2
    assert all(o["queue_status"] == "PR_READY" for o in outcomes)

    metrics = telemetry.get_dashboard_metrics()
    assert metrics.total_tickets_tracked >= 2
    assert metrics.total_spans >= 2
    assert backlog.get_ticket("FEAT-LOOP-1") is not None
    assert backlog.get_ticket("FEAT-LOOP-1").status == "PR_READY"  # type: ignore[union-attr]
    assert backlog.get_ticket("FEAT-LOOP-2") is not None
    assert backlog.get_ticket("FEAT-LOOP-2").status == "PR_READY"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_async_only_checkpointer_works_across_worker_stdio_and_service(tmp_path: Path):
    import io
    import json
    from types import SimpleNamespace

    from batuta.mcp_server.protocol import McpJsonRpcHandler, arun_stdio_server

    backlog, scheduler, telemetry, _, _ = _build_env(tmp_path)
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="ASYNC-PG-1",
            source="HUMAN_CLI",
            title="Async postgres worker task",
            description="Verify ainvoke path without sync invoke",
            repo_url=str(tmp_path),
            target_files=["src/app.py"],
            labels=["type:feature"],
        )
    )

    class _AsyncOnlyCheckpointer:
        async def alist(self, config):
            del config
            yield SimpleNamespace(config={"configurable": {"thread_id": "batuta-ORPHAN-1"}})

    class _AsyncOnlyGraph:
        checkpointer = _AsyncOnlyCheckpointer()

        def invoke(self, *args, **kwargs):
            raise NotImplementedError("Sync invoke forbidden on AsyncPostgresSaver")

        def get_state(self, *args, **kwargs):
            raise NotImplementedError("Sync get_state forbidden on AsyncPostgresSaver")

        async def ainvoke(self, inp, config=None):
            del inp, config
            return {"pr_url": "https://example.org/pull/42", "status": "PR_CREATED"}

        async def aget_state(self, config):
            tid = config["configurable"]["thread_id"]
            if tid == "batuta-ORPHAN-1":
                intr = SimpleNamespace(
                    value={
                        "thread_id": tid,
                        "ticket_id": "ORPHAN-1",
                        "trigger_reason": "Schema migration",
                        "risk_level": "HIGH",
                        "architectural_summary": "Add column",
                        "security_verdict_summary": "Needs approval",
                        "diff_stat_summary": "1 file",
                    }
                )
                return SimpleNamespace(
                    next=("hitl_escalation",), tasks=[SimpleNamespace(interrupts=[intr])], values={}
                )
            return SimpleNamespace(next=(), tasks=[], values={})

    async_graph = _AsyncOnlyGraph()

    # 1. Worker loop runs via ainvoke without calling sync invoke()
    outcomes = await run_worker_loop(scheduler, async_graph, poll_interval=0.01, max_cycles=1)
    assert len(outcomes) == 1
    assert outcomes[0]["queue_status"] == "PR_READY"

    # 2. Control service discovers orphan Postgres thread via checkpointer.alist()
    service = BatutaControlService(
        graph=async_graph,
        backlog_store=backlog,
        scheduler=scheduler,
        knowledge_store=KnowledgeStore(tmp_path / "k"),
        telemetry_store=telemetry,
        audit_log=GovernanceAuditLog(tmp_path / "a.db"),
    )
    pending = await service.acall_tool("list_pending_approvals", {})
    assert any(p["thread_id"] == "batuta-ORPHAN-1" for p in pending["pending_approvals"])

    # 3. arun_stdio_server dispatches through ahandle_message without sync get_state()
    in_buf = io.StringIO(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "list_pending_approvals", "arguments": {}},
            }
        )
        + "\n"
    )
    out_buf = io.StringIO()
    await arun_stdio_server(McpJsonRpcHandler(service), stdin_stream=in_buf, stdout_stream=out_buf)
    resp = json.loads(out_buf.getvalue().strip())
    assert resp["id"] == 7
    assert "error" not in resp
    assert (
        resp["result"]["structuredContent"]["pending_approvals"][0]["thread_id"]
        == "batuta-ORPHAN-1"
    )


def test_stale_in_progress_lease_recovery_and_heartbeat(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    backlog, scheduler, _, _, _ = _build_env(tmp_path)
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="LEASE-1",
            source="HUMAN_CLI",
            title="Stale worker lease test",
            description="Ensure crashed workers release IN_PROGRESS leases",
            repo_url=str(tmp_path),
            target_files=["src/a.py"],
            labels=["type:feature"],
        )
    )
    claimed = backlog.claim_next_runnable(worker_id="dead-worker-1")
    assert claimed is not None
    ticket, _ = claimed
    assert ticket.claimed_by == "dead-worker-1"
    assert ticket.heartbeat_at is not None

    # Active heartbeat prevents premature reaping
    assert backlog.heartbeat_ticket("LEASE-1", "dead-worker-1") is True
    assert backlog.reap_stale_leases(lease_ttl_seconds=60.0) == []

    # Simulate 20-minute-old heartbeat -> reaped cleanly back to QUEUED
    future_now = datetime.now(UTC) + timedelta(minutes=20)
    recovered = backlog.reap_stale_leases(lease_ttl_seconds=60.0, now=future_now)
    assert recovered == ["LEASE-1"]

    refreshed = backlog.get_ticket("LEASE-1")
    assert refreshed is not None
    assert refreshed.status == "QUEUED"
    assert refreshed.claimed_by is None


@pytest.mark.asyncio
async def test_cross_process_preemption_and_worker_sse_event_broadcast(tmp_path: Path) -> None:
    from batuta.backlog.scheduler import PreemptionCoordinator

    db_path = tmp_path / "shared_backlog.db"
    store_a = BacklogStore(db_path)
    store_b = BacklogStore(db_path)

    coord_serve = PreemptionCoordinator(store_a)
    coord_worker = PreemptionCoordinator(store_b)
    assert coord_worker.should_preempt_track_b() is False

    # Process A (batuta serve) triggers manual preemption -> Process B (batuta worker) sees it
    coord_serve.trigger_track_a_preemption()
    assert coord_worker.should_preempt_track_b() is True

    coord_serve.clear_preemption_flag()
    assert coord_worker.should_preempt_track_b() is False

    # Worker completion broadcasts live SSE events via service.publish_event
    _, scheduler, _, graph, service = _build_env(tmp_path)
    queue = service.subscribe_events()
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="SSE-WRK-1",
            source="HUMAN_CLI",
            title="Broadcast worker cycle",
            description="Emit SSE event when worker finishes",
            repo_url=str(tmp_path),
            target_files=["src/a.py"],
            labels=["type:feature"],
        )
    )
    await run_worker_loop(
        scheduler,
        graph,
        poll_interval=0.01,
        max_cycles=1,
        on_cycle_complete=lambda out: service.publish_event("worker_cycle_complete", out),
    )
    evt = queue.get_nowait()
    assert evt["event"] == "worker_cycle_complete"
    assert evt["data"]["ticket_id"] == "SSE-WRK-1"
    service.unsubscribe_events(queue)


@pytest.mark.asyncio
async def test_default_worker_concurrency_parallel_pool_and_retry_backoff(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    from batuta.backlog.scheduler import default_worker_concurrency

    # 1. Default concurrency formula: min(N/2, 4) floored to 1
    for cpus, expected in [(1, 1), (2, 1), (4, 2), (6, 3), (8, 4), (16, 4), (None, 1)]:
        monkeypatch.setattr("os.cpu_count", lambda c=cpus: c)
        assert default_worker_concurrency() == expected

    # 2. Parallel worker pool executes multiple tickets concurrently
    backlog = BacklogStore(tmp_path / "par_backlog.db")
    registry = ModelRegistry("config/models.yaml")
    scheduler = DualTrackScheduler(
        backlog_store=backlog,
        triage_router=TriageRouterAgent(registry, dry_run=True),
        max_retries=2,
        retry_base_delay_seconds=0.35,
    )
    for idx in range(3):
        scheduler.submit_work_item(
            IncomingWorkItem(
                ticket_id=f"PAR-{idx}",
                source="HUMAN_CLI",
                title=f"Parallel task {idx}",
                description="Run concurrently",
                repo_url=str(tmp_path),
                target_files=[f"src/p{idx}.py"],
                labels=["type:feature"],
            )
        )

    active_now = 0
    peak_concurrent = 0

    class _ParallelFakeGraph:
        async def ainvoke(self, inp, config=None):
            nonlocal active_now, peak_concurrent
            del config
            active_now += 1
            peak_concurrent = max(peak_concurrent, active_now)
            await asyncio.sleep(0.06)
            active_now -= 1
            tid = inp["task"]["ticket_id"]
            return {"pr_url": f"https://example.org/pull/{tid}", "status": "PR_CREATED"}

    outcomes = await run_worker_loop(
        scheduler, _ParallelFakeGraph(), poll_interval=0.01, max_cycles=3, concurrency=3
    )
    assert len(outcomes) == 3
    assert all(o["queue_status"] == "PR_READY" for o in outcomes)
    assert peak_concurrent >= 2

    # 3. Transient failure triggers exponential backoff retry and recovers on attempt 2
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="FLAKY-1",
            source="HUMAN_CLI",
            title="Transient outage test",
            description="Fails once then succeeds",
            repo_url=str(tmp_path),
            target_files=["src/flaky.py"],
            labels=["type:feature"],
        )
    )
    attempts_seen = 0

    class _FlakyGraph:
        async def ainvoke(self, inp, config=None):
            nonlocal attempts_seen
            del inp, config
            attempts_seen += 1
            if attempts_seen == 1:
                raise RuntimeError("503 upstream timeout")
            return {"pr_url": "https://example.org/pull/FLAKY-1", "status": "PR_CREATED"}

    flaky_graph = _FlakyGraph()
    first = await scheduler.arun_next_ticket(flaky_graph)
    assert first is not None
    assert first["queue_status"] == "RETRY_SCHEDULED"
    assert first["retry_count"] == 1
    # Immediately polling during backoff window returns None
    assert backlog.peek_next_runnable() is None

    await asyncio.sleep(0.40)
    second = await scheduler.arun_next_ticket(flaky_graph)
    assert second is not None
    assert second["queue_status"] == "PR_READY"
    assert attempts_seen == 2

    # 4. Exhausting max_retries marks ticket FAILED permanently
    scheduler_exhaust = DualTrackScheduler(
        backlog_store=backlog,
        triage_router=TriageRouterAgent(registry, dry_run=True),
        max_retries=1,
        retry_base_delay_seconds=0.01,
    )
    scheduler_exhaust.submit_work_item(
        IncomingWorkItem(
            ticket_id="PERMFAIL-1",
            source="HUMAN_CLI",
            title="Permanent failure test",
            description="Always raises",
            repo_url=str(tmp_path),
            target_files=["src/fail.py"],
            labels=["type:feature"],
        )
    )

    class _AlwaysFailGraph:
        async def ainvoke(self, inp, config=None):
            del inp, config
            raise RuntimeError("boom")

    r1 = await scheduler_exhaust.arun_next_ticket(_AlwaysFailGraph())
    assert r1 is not None and r1["queue_status"] == "RETRY_SCHEDULED"
    await asyncio.sleep(0.03)
    r2 = await scheduler_exhaust.arun_next_ticket(_AlwaysFailGraph())
    assert r2 is not None and r2["queue_status"] == "FAILED"
    failed_t = backlog.get_ticket("PERMFAIL-1")
    assert failed_t is not None and failed_t.status == "FAILED"


@pytest.mark.asyncio
async def test_worker_cancellation_releases_ticket_worker_fencing_and_backoff_track_a(
    tmp_path: Path,
) -> None:
    import asyncio

    backlog = BacklogStore(tmp_path / "race_backlog.db")
    registry = ModelRegistry("config/models.yaml")
    scheduler = DualTrackScheduler(
        backlog_store=backlog,
        triage_router=TriageRouterAgent(registry, dry_run=True),
        worker_id="worker-A",
        max_retries=2,
        retry_base_delay_seconds=30.0,
    )
    scheduler.submit_work_item(
        IncomingWorkItem(
            ticket_id="CANCEL-1",
            source="HUMAN_CLI",
            title="Cancellable ticket",
            description="Must return to QUEUED on worker shutdown",
            repo_url=str(tmp_path),
            target_files=["src/c.py"],
            labels=["type:feature"],
        )
    )

    started = asyncio.Event()

    class _SlowGraph:
        async def ainvoke(self, inp, config=None):
            del inp, config
            started.set()
            await asyncio.sleep(10.0)
            return {"pr_url": "never"}

    worker_task = asyncio.create_task(
        run_worker_loop(scheduler, _SlowGraph(), poll_interval=0.01, max_cycles=1, concurrency=1)
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    worker_task.cancel()
    await worker_task

    released = backlog.get_ticket("CANCEL-1")
    assert released is not None
    assert released.status == "QUEUED"
    assert released.claimed_by is None

    # Worker fencing prevents stale worker-A from clobbering worker-B's active lease
    claimed = backlog.claim_next_runnable(worker_id="worker-B")
    assert claimed is not None
    backlog.update_status("CANCEL-1", "FAILED", expected_worker_id="worker-A")
    still_owned = backlog.get_ticket("CANCEL-1")
    assert still_owned is not None
    assert still_owned.status == "IN_PROGRESS"
    assert still_owned.claimed_by == "worker-B"

    # Track-A ticket in future retry backoff does not falsely trigger Track-B preemption
    requeued, _ = backlog.schedule_retry(
        "CANCEL-1", delay_seconds=60.0, max_retries=2, expected_worker_id="worker-B"
    )
    assert requeued is True
    assert backlog.has_queued_track_a() is False
