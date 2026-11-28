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


def test_batched_async_exporters_and_env_config_wiring(tmp_path, monkeypatch):
    from batuta import __version__
    from batuta.governance.config import TelemetryExportConfig
    from batuta.telemetry.exporters import (
        BatchedAsyncSpanExporter,
        JsonlFileExporter,
        LangfuseHttpExporter,
        OtlpHttpSpanExporter,
        build_exporters_from_config,
        span_to_otlp_payload,
    )

    sample_span = SpanRecord(
        trace_id="tr-async-1",
        span_id="sp-async-1",
        ticket_id="T-EXP-1",
        thread_id="batuta-T-EXP-1",
        agent_role="implementer_coder",
        phase="IMPLEMENT",
        total_tokens=42,
        started_at="2026-11-28T00:00:00+00:00",
        ended_at="2026-11-28T00:00:01+00:00",
    )

    # 1. OTLP payload scope version stays synchronized with batuta.__version__
    otlp_payload = span_to_otlp_payload(sample_span)
    scope = otlp_payload["resourceSpans"][0]["scopeSpans"][0]["scope"]
    assert scope["version"] == __version__

    # 2. BatchedAsyncSpanExporter delivers batches off-thread and flushes cleanly
    delivered: list[list[str]] = []

    class _FakeBatchExporter:
        def export_span(self, span: SpanRecord) -> None:
            delivered.append([span.span_id])

        def export_batch(self, spans: list[SpanRecord]) -> None:
            delivered.append([s.span_id for s in spans])

    async_exp = BatchedAsyncSpanExporter(
        _FakeBatchExporter(), batch_size=2, flush_interval_seconds=5.0
    )
    try:
        async_exp.export_span(sample_span)
        async_exp.export_span(sample_span.model_copy(update={"span_id": "sp-async-2"}))
        async_exp.export_span(sample_span.model_copy(update={"span_id": "sp-async-3"}))
        async_exp.flush(timeout=3.0)
    finally:
        async_exp.close()

    flat_ids = [sid for batch in delivered for sid in batch]
    assert flat_ids == ["sp-async-1", "sp-async-2", "sp-async-3"]

    # 3. build_exporters_from_config auto-wires JSONL, OTLP, and Langfuse from env/config
    jsonl_out = tmp_path / "auto_traces.jsonl"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-api-key=secret123,x-env=ci")
    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")

    exporters = build_exporters_from_config(TelemetryExportConfig(jsonl_path=str(jsonl_out)))
    try:
        assert len(exporters) == 3
        assert isinstance(exporters[0], JsonlFileExporter)
        assert isinstance(exporters[1], BatchedAsyncSpanExporter)
        assert isinstance(exporters[1].inner, OtlpHttpSpanExporter)
        assert exporters[1].inner.headers == {"x-api-key": "secret123", "x-env": "ci"}
        assert isinstance(exporters[2], BatchedAsyncSpanExporter)
        assert isinstance(exporters[2].inner, LangfuseHttpExporter)
    finally:
        for exp in exporters:
            if isinstance(exp, BatchedAsyncSpanExporter):
                exp.close()


def test_batched_exporter_idle_no_spin_and_stream_error_and_cost_lookup(
    tmp_path, monkeypatch
) -> None:
    import asyncio

    from batuta.gateway.model_registry import ModelEndpointConfig, estimate_call_cost_usd
    from batuta.telemetry.exporters import BatchedAsyncSpanExporter

    # 1. Idle BatchedAsyncSpanExporter sleeps full flush_interval_seconds instead of 100Hz spin
    class _CountingQueue:
        def __init__(self, inner):
            self._inner = inner
            self.timeouts: list[float] = []

        def get(self, timeout=None):
            if timeout is not None:
                self.timeouts.append(timeout)
            return self._inner.get(timeout=timeout)

        def put_nowait(self, item):
            return self._inner.put_nowait(item)

        def put(self, item, timeout=None):
            return self._inner.put(item, timeout=timeout)

    class _NoopExp:
        def export_span(self, span: SpanRecord) -> None:
            del span

    exp = BatchedAsyncSpanExporter(_NoopExp(), batch_size=4, flush_interval_seconds=0.1)
    cq = _CountingQueue(exp._queue)
    exp._queue = cq  # type: ignore[assignment]
    try:
        time.sleep(0.28)
    finally:
        exp.close()
    # In 0.28s with 0.1s flush interval, should wake <= 5 times (never ~28x at 100Hz!)
    assert len(cq.timeouts) <= 6

    # 2. IPv6 localhost is $0 and google endpoints look up gemini/<model> in litellm.model_cost
    v6_ep = ModelEndpointConfig(
        provider="openai_compatible", model="qwen", base_url="http://[::1]:11434/v1"
    )
    assert estimate_call_cost_usd(v6_ep, 1, 1000, 1000) == 0.0

    monkeypatch.setattr(
        "litellm.model_cost",
        {"gemini/custom-flash": {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002}},
    )
    g_ep = ModelEndpointConfig(provider="google", model="custom-flash")
    assert abs(estimate_call_cost_usd(g_ep, 2, 100, 50) - 0.2) < 1e-9

    # 3. achat_completion_stream captures telemetry context at call time & logs ERROR on mid-stream failure
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    store = TelemetryStore(tmp_path / "stream_err.db")
    registry = ModelRegistry("config/models.yaml")
    registry.attach_telemetry(store)

    async def _failing_stream(**kwargs):
        del kwargs

        async def _gen():
            yield {"choices": [{"delta": {"content": "partial"}}]}
            raise RuntimeError("upstream reset")

        return _gen()

    monkeypatch.setattr("litellm.acompletion", _failing_stream)

    async def _run_stream() -> None:
        with active_telemetry_context(
            ticket_id="T-STR-1", thread_id="batuta-T-STR-1", phase="IMPLEMENT"
        ):
            stream_iter, meta = await registry.achat_completion_stream(
                requested_rank=1,
                agent_name="implementer_coder",
                messages=[{"role": "user", "content": "hello"}],
            )
            assert meta.requested_rank == 1
            assert meta.resolved_rank == 2
        # Iterate OUTSIDE active_telemetry_context -> captured context still records ERROR span!
        try:
            async for _ in stream_iter:
                pass
        except RuntimeError:
            pass

    asyncio.run(_run_stream())
    spans = store.list_spans(ticket_id="T-STR-1")
    assert len(spans) == 1
    assert spans[0].status == "ERROR"
    assert "upstream reset" in (spans[0].error_message or "")
