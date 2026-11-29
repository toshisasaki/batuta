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
