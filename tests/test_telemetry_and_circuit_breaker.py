import json
import time

from langgraph.checkpoint.memory import MemorySaver

from batuta.gateway.model_registry import ModelRegistry, active_telemetry_context
from batuta.governance.circuit_breaker import CircuitBreakerTrippedError, TicketCircuitBreaker
from batuta.governance.config import CircuitBreakerConfig
from batuta.governance.notifications import InterruptNotifier
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.exporters import JsonlFileExporter
from batuta.telemetry.schemas import SpanRecord
from batuta.telemetry.store import TelemetryStore
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def test_telemetry_tracks_tokens_cost_hydration_savings_and_otel_export(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    jsonl_path = tmp_path / "traces.jsonl"
    store = TelemetryStore(tmp_path / "telemetry.db", exporters=[JsonlFileExporter(jsonl_path)])
    registry = ModelRegistry("config/models.yaml")
    registry.attach_telemetry(store)

    def fake_completion(**kwargs):
        return {
            "id": "cmpl-tel-1",
            "object": "chat.completion",
            "model": kwargs["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
        }

    monkeypatch.setattr("litellm.completion", fake_completion)

    with active_telemetry_context(ticket_id="T-TEL-1", thread_id="batuta-T-TEL-1", phase="DEBATE"):
        registry.chat_completion(
            requested_rank=2,
            agent_name="implementer_coder",
            messages=[{"role": "user", "content": "analyze"}],
        )

    store.record_hydration_savings(
        ticket_id="T-TEL-1",
        thread_id="batuta-T-TEL-1",
        active_entries_count=3,
        tokens_saved_per_entry=650,
    )

    metrics = store.get_dashboard_metrics()
    assert metrics.total_tickets_tracked == 1
    assert metrics.total_tokens == 1500
    assert metrics.total_cost_usd > 0.0
    assert metrics.estimated_tokens_saved_by_hydration == 1950
    assert jsonl_path.exists()
    lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert "resourceSpans" in lines[0]["otlp"]


def test_token_and_wall_time_circuit_breakers_halt_runaway_workflow(tmp_path):
    # Subtest A: Token budget exceeded during run_implementer destroys sandbox & pauses at HITL
    tel_store = TelemetryStore(tmp_path / "telemetry_tok.db")
    breaker = TicketCircuitBreaker(
        CircuitBreakerConfig(max_tokens_per_ticket=500, max_wall_time_seconds_per_ticket=60.0),
        tel_store,
    )
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    notifier = InterruptNotifier()
    harness = HeadlessCodingHarness()

    def runaway_patch(**kw):
        tel_store.record_span(
            SpanRecord(
                trace_id="tr-1",
                span_id="sp-1",
                ticket_id=kw["ticket_id"],
                thread_id=f"batuta-{kw['ticket_id']}",
                agent_role="implementer_coder",
                phase="IMPLEMENT",
                total_tokens=900,
                started_at="2026-11-22T00:00:00+00:00",
                ended_at="2026-11-22T00:00:01+00:00",
            )
        )
        breaker.check_before_step(kw["ticket_id"])
        raise AssertionError("Should have tripped circuit breaker")

    harness.execute_patch = runaway_patch  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "k1"),
        sandbox_manager=sandbox_mgr,
        coding_harness=harness,
        gate_runner=VerificationGateRunner(),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel_store,
        circuit_breaker=breaker,
        notifier=notifier,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    init_state: BatutaWorkflowState = {
        "task": {
            "ticket_id": "T-RUNAWAY",
            "repo_url": str(tmp_path),
            "base_branch": "main",
            "title": "Runaway loop test",
            "description": "Trip token circuit breaker",
            "target_files": ["src/app.py"],
            "test_commands": ["pytest -q"],
            "lint_commands": ["ruff check ."],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": "batuta-T-RUNAWAY",
        "sandbox_id": None,
        "branch_name": "batuta/T-RUNAWAY",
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
    res = graph.invoke(init_state, config={"configurable": {"thread_id": "batuta-T-RUNAWAY"}})
    assert "__interrupt__" in res
    assert res["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert res["hitl_stage"] == "CIRCUIT_BREAKER"
    assert sandbox_mgr._active_sessions == {}
    assert len(notifier.list_recent_notifications()) == 1

    # Subtest B: Wall-time circuit breaker
    wall_breaker = TicketCircuitBreaker(
        CircuitBreakerConfig(max_wall_time_seconds_per_ticket=0.01),
        TelemetryStore(tmp_path / "telemetry_wall.db"),
    )
    wall_breaker.start_ticket_timer("T-WALL")
    time.sleep(0.03)
    try:
        wall_breaker.check_before_step("T-WALL")
        raise AssertionError("Expected MAX_WALL_TIME CircuitBreakerTrippedError")
    except CircuitBreakerTrippedError as exc:
        assert exc.reason == "MAX_WALL_TIME"
