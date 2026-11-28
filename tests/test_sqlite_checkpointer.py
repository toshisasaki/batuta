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


def test_sqlite_checkpointer_lru_cache_eviction_and_batuta_gc_retention(
    tmp_path: Path, capsys
) -> None:
    import json
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from batuta.cli import main as cli_main
    from batuta.telemetry.schemas import SpanRecord

    cp_db = tmp_path / "lru_cp.db"
    tel_db = tmp_path / "gc_tel.db"
    aud_db = tmp_path / "gc_aud.db"
    bl_db = tmp_path / "gc_bl.db"

    saver = SqliteCheckpointSaver(cp_db, max_cached_threads=3)
    # Write 6 distinct threads -> RAM cache stays bounded to <= 3, SQLite retains all 6
    for idx in range(6):
        tid = f"batuta-LRU-{idx}"
        cfg = {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}
        cp = {
            "v": 1,
            "id": f"cp-{idx}",
            "ts": datetime.now(UTC).isoformat(),
            "channel_values": {"x": idx},
            "channel_versions": {},
            "versions_seen": {},
        }
        saver.put(cfg, cp, {"source": "input", "step": 0, "parents": {}}, {})
    assert len(saver.storage) <= 3
    assert len(saver.list_thread_ids()) == 6

    # Backdate LRU-0 & LRU-1 to 40 days ago, and also add an old HITL-interrupted thread
    old_ts = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    deps = _make_deps(tmp_path)
    graph = build_workflow_graph(deps, checkpointer=saver)
    hitl_tid = "batuta-OLD-HITL"
    graph.invoke(
        {
            "task": {
                "ticket_id": "OLD-HITL",
                "repo_url": str(tmp_path),
                "base_branch": "main",
                "title": "Old paused HITL",
                "description": "Must survive gc",
                "target_files": ["src/app.py"],
                "initial_rank": 1,
                "max_attempts": 3,
            },
            "thread_id": hitl_tid,
            "sandbox_id": None,
            "branch_name": "batuta/OLD-HITL",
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
        },
        config={"configurable": {"thread_id": hitl_tid}},
    )
    with sqlite3.connect(str(cp_db)) as conn:
        conn.execute(
            "UPDATE lg_checkpoints SET created_at = ? WHERE thread_id IN (?, ?, ?)",
            (old_ts, "batuta-LRU-0", "batuta-LRU-1", hitl_tid),
        )
        conn.commit()

    # Seed old & fresh telemetry spans + old & fresh revoked tokens
    tel = TelemetryStore(tel_db)
    tel.record_span(
        SpanRecord(
            trace_id="t1",
            span_id="old-span",
            ticket_id="OLD-1",
            thread_id="batuta-OLD-1",
            agent_role="implementer_coder",
            phase="IMPLEMENT",
            started_at=old_ts,
            ended_at=old_ts,
        )
    )
    now_iso = datetime.now(UTC).isoformat()
    tel.record_span(
        SpanRecord(
            trace_id="t2",
            span_id="new-span",
            ticket_id="NEW-1",
            thread_id="batuta-NEW-1",
            agent_role="implementer_coder",
            phase="IMPLEMENT",
            started_at=now_iso,
            ended_at=now_iso,
        )
    )

    aud = GovernanceAuditLog(aud_db)
    aud.revoke_token("jti-old", revoked_by="admin", reason="expired")
    aud.revoke_token("jti-new", revoked_by="admin", reason="active")
    with sqlite3.connect(str(aud_db)) as conn:
        conn.execute("UPDATE revoked_tokens SET revoked_at = ? WHERE jti = ?", (old_ts, "jti-old"))
        conn.commit()

    # Dry-run GC reports counts without mutating storage
    rc_dry = cli_main(
        [
            "gc",
            "--older-than-days",
            "14",
            "--checkpoints-db",
            str(cp_db),
            "--backlog-db",
            str(bl_db),
            "--telemetry-db",
            str(tel_db),
            "--audit-db",
            str(aud_db),
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["pruned_checkpoint_threads"] == ["batuta-LRU-0", "batuta-LRU-1"]
    assert hitl_tid not in dry_out["pruned_checkpoint_threads"]
    assert dry_out["pruned_telemetry_spans"] == 1
    assert dry_out["pruned_revoked_tokens"] == 1
    assert len(tel.list_spans()) == 2

    # Real GC deletes old completed items while keeping fresh & paused HITL threads intact
    rc_real = cli_main(
        [
            "gc",
            "--older-than-days",
            "14",
            "--checkpoints-db",
            str(cp_db),
            "--backlog-db",
            str(bl_db),
            "--telemetry-db",
            str(tel_db),
            "--audit-db",
            str(aud_db),
        ]
    )
    assert rc_real == 0
    real_out = json.loads(capsys.readouterr().out)
    assert real_out["pruned_checkpoint_threads"] == ["batuta-LRU-0", "batuta-LRU-1"]
    remaining_threads = SqliteCheckpointSaver(cp_db).list_thread_ids()
    assert hitl_tid in remaining_threads
    assert "batuta-LRU-0" not in remaining_threads
    assert [s.span_id for s in tel.list_spans()] == ["new-span"]
    assert aud.is_token_revoked("jti-old") is False
    assert aud.is_token_revoked("jti-new") is True


def test_sqlite_checkpointer_thread_safety_put_writes_and_subgraph_interrupt_gc(
    tmp_path: Path,
) -> None:
    import asyncio
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime, timedelta

    cp_db = tmp_path / "concurrent_cp.db"
    saver = SqliteCheckpointSaver(cp_db, max_cached_threads=4)

    def _write_thread(idx: int) -> None:
        tid = f"batuta-THR-{idx}"
        cfg = {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}
        cp = {
            "v": 1,
            "id": f"cp-{idx}",
            "ts": datetime.now(UTC).isoformat(),
            "channel_values": {"v": idx},
            "channel_versions": {},
            "versions_seen": {},
        }
        saver.put(cfg, cp, {"source": "input", "step": 0, "parents": {}}, {})
        wcfg = {
            "configurable": {"thread_id": tid, "checkpoint_ns": "", "checkpoint_id": f"cp-{idx}"}
        }
        # First positive-index write should be preserved on duplicate put_writes (INSERT OR IGNORE)
        saver.put_writes(wcfg, [("out", f"first-{idx}")], task_id="task-1")
        saver.put_writes(wcfg, [("out", f"second-{idx}")], task_id="task-1")
        assert saver.get_tuple(cfg) is not None

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_write_thread, i) for i in range(10)]
        for f in futs:
            f.result()

    # list(None) reloads all threads, then trims in-memory cache back down to max_cached_threads
    all_tuples = list(saver.list(None))
    assert len(all_tuples) == 10
    assert len(saver.storage) <= 4

    # Verify INSERT OR IGNORE preserved the initial write_idx >= 0 value in SQLite
    fresh = SqliteCheckpointSaver(cp_db)
    tup0 = fresh.get_tuple({"configurable": {"thread_id": "batuta-THR-0"}})
    assert tup0 is not None
    assert tup0.pending_writes is not None
    assert any(ch == "out" and val == "first-0" for _, ch, val in tup0.pending_writes)

    # Verify subgraph (non-root checkpoint_ns) __interrupt__ protects thread from GC pruning
    sub_tid = "batuta-SUBGRAPH-INT"
    sub_cfg = {"configurable": {"thread_id": sub_tid, "checkpoint_ns": "sub:1"}}
    fresh.put(
        sub_cfg,
        {
            "v": 1,
            "id": "cp-sub-1",
            "ts": datetime.now(UTC).isoformat(),
            "channel_values": {},
            "channel_versions": {},
            "versions_seen": {},
        },
        {"source": "input", "step": 0, "parents": {}},
        {},
    )
    fresh.put_writes(
        {
            "configurable": {
                "thread_id": sub_tid,
                "checkpoint_ns": "sub:1",
                "checkpoint_id": "cp-sub-1",
            }
        },
        [("__interrupt__", ("paused_in_subgraph",))],
        task_id="sub-task",
    )
    old_ts = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    with sqlite3.connect(str(cp_db)) as conn:
        conn.execute(
            "UPDATE lg_checkpoints SET created_at = ? WHERE thread_id IN (?, ?)",
            (old_ts, sub_tid, "batuta-THR-0"),
        )
        conn.commit()

    pruned = fresh.prune_older_than(7)
    assert "batuta-THR-0" in pruned
    assert sub_tid not in pruned

    # Async interface works cleanly off-thread
    async def _check_async() -> None:
        t = await fresh.aget_tuple({"configurable": {"thread_id": "batuta-THR-1"}})
        assert t is not None
        listed = [item async for item in fresh.alist(None)]
        assert len(listed) >= 9

    asyncio.run(_check_async())
