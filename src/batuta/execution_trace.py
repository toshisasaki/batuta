"""Thread-safe in-memory execution trace tracker and contextvars sub-step logging hooks."""

from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

logger = logging.getLogger(__name__)

LogCategory = Literal["lifecycle", "llm", "coding", "gate", "diff", "hitl", "error"]
LogLevel = Literal["info", "warn", "error"]
StepStatus = Literal["pending", "running", "completed", "failed", "paused"]


@dataclass
class ExecutionLogEntry:
    seq: int
    ts: str
    node: str
    category: LogCategory
    level: LogLevel
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "node": self.node,
            "category": self.category,
            "level": self.level,
            "message": self.message,
        }


@dataclass
class StepTraceRecord:
    node: str
    status: StepStatus = "running"
    started_at: str = ""
    ended_at: str | None = None
    duration_ms: float | None = None
    summary: str = ""
    _started_mono: float = field(default_factory=time.monotonic, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": round(self.duration_ms, 1) if self.duration_ms is not None else None,
            "summary": self.summary,
        }


@dataclass
class _ThreadExecutionState:
    thread_id: str
    ticket_id: str
    title: str = ""
    track: str = ""
    worker_id: str = "control"
    current_node: str = "running"
    status: str = "RUNNING"
    rank: int | None = None
    attempt: int | None = None
    detail: str = ""
    active: bool = True
    workspace_path: str | None = None
    started_at: str = ""
    updated_at: str = ""
    steps: dict[str, StepTraceRecord] = field(default_factory=dict)
    logs: list[ExecutionLogEntry] = field(default_factory=list)
    next_seq: int = 1

    def summary_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "ticket_id": self.ticket_id,
            "title": self.title,
            "track": self.track,
            "worker_id": self.worker_id,
            "current_node": self.current_node,
            "status": self.status,
            "rank": self.rank,
            "attempt": self.attempt,
            "detail": self.detail,
            "active": self.active,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "log_count": len(self.logs),
            "last_seq": self.next_seq - 1,
            "step_statuses": {k: v.status for k, v in self.steps.items()},
        }


class ExecutionTraceTracker:
    """Bounded, thread-safe tracker for active & recent worker executions and live sub-step logs."""

    def __init__(
        self,
        *,
        max_threads: int = 40,
        max_logs_per_thread: int = 250,
        max_recent_activity: int = 40,
    ) -> None:
        self._lock = threading.RLock()
        self._max_threads = max(5, int(max_threads))
        self._max_logs = max(20, int(max_logs_per_thread))
        self._max_activity = max(10, int(max_recent_activity))
        self._threads: OrderedDict[str, _ThreadExecutionState] = OrderedDict()
        self._recent_activity: list[dict[str, Any]] = []
        self._listeners: list[Callable[[str, dict[str, Any]], None]] = []

    def add_listener(self, callback: Callable[[str, dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def _notify(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(event_type, payload)
            except Exception as exc:
                logger.debug("ExecutionTraceTracker listener failed for %s: %s", event_type, exc)

    def _get_or_create(
        self, thread_id: str, ticket_id: str = "", now_iso: str = ""
    ) -> _ThreadExecutionState:
        now = now_iso or datetime.now(UTC).isoformat()
        state = self._threads.get(thread_id)
        if state is None:
            state = _ThreadExecutionState(
                thread_id=thread_id,
                ticket_id=ticket_id or thread_id.removeprefix("batuta-"),
                started_at=now,
                updated_at=now,
            )
            self._threads[thread_id] = state
            while len(self._threads) > self._max_threads:
                evict_key = next(
                    (k for k, v in self._threads.items() if not v.active),
                    next(iter(self._threads)),
                )
                self._threads.pop(evict_key, None)
        else:
            self._threads.move_to_end(thread_id)
        return state

    @staticmethod
    def _close_running_steps(
        state: _ThreadExecutionState,
        *,
        except_node: str | None,
        final_status: StepStatus,
        now_iso: str,
    ) -> None:
        now_mono = time.monotonic()
        for step_name, rec in state.steps.items():
            if step_name == except_node:
                continue
            if rec.status == "running":
                rec.status = final_status
                rec.ended_at = now_iso
                rec.duration_ms = max(0.0, (now_mono - rec._started_mono) * 1000.0)

    def record_progress(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Updates execution state, step timing/status, recent activity, and emits node_progress."""
        thread_id = str(payload.get("thread_id") or "").strip()
        if not thread_id:
            return {}
        now_iso = datetime.now(UTC).isoformat()
        with self._lock:
            state = self._get_or_create(
                thread_id, str(payload.get("ticket_id") or ""), now_iso=now_iso
            )
            if payload.get("ticket_id"):
                state.ticket_id = str(payload["ticket_id"])
            if payload.get("title"):
                state.title = str(payload["title"])
            if payload.get("track"):
                state.track = str(payload["track"])
            if payload.get("worker_id"):
                state.worker_id = str(payload["worker_id"])
            if payload.get("rank") is not None:
                state.rank = int(payload["rank"])
            if payload.get("attempt") is not None:
                state.attempt = int(payload["attempt"])
            if payload.get("workspace_path"):
                state.workspace_path = str(payload["workspace_path"])

            node = str(payload.get("current_node") or state.current_node or "running")
            status = str(payload.get("status") or state.status or "RUNNING")
            active = bool(payload.get("active", True))
            detail = str(payload.get("detail") or "")
            is_enter = bool(payload.get("node_enter", False))

            state.current_node = node
            state.status = status
            state.active = active
            state.detail = detail
            state.updated_at = now_iso

            if active:
                if is_enter:
                    self._close_running_steps(
                        state, except_node=node, final_status="completed", now_iso=now_iso
                    )
                    state.steps[node] = StepTraceRecord(
                        node=node,
                        status="running",
                        started_at=now_iso,
                        summary=detail,
                    )
                else:
                    # Node yielded completion from graph.astream
                    existing_step = state.steps.get(node)
                    now_mono = time.monotonic()
                    if existing_step is None:
                        state.steps[node] = StepTraceRecord(
                            node=node,
                            status="completed",
                            started_at=now_iso,
                            ended_at=now_iso,
                            duration_ms=0.0,
                            summary=detail or status,
                        )
                    elif existing_step.status == "running":
                        existing_step.status = "completed"
                        existing_step.ended_at = now_iso
                        existing_step.duration_ms = max(
                            0.0, (now_mono - existing_step._started_mono) * 1000.0
                        )
                        if detail:
                            existing_step.summary = detail
            else:
                upper_st = status.upper()
                term_status: StepStatus = (
                    "failed"
                    if "FAIL" in upper_st or "ERROR" in upper_st
                    else ("paused" if "HITL" in upper_st or "PAUSED" in upper_st else "completed")
                )
                self._close_running_steps(
                    state, except_node=None, final_status=term_status, now_iso=now_iso
                )

            summary = state.summary_dict()
            self._recent_activity.append(summary)
            if len(self._recent_activity) > self._max_activity:
                self._recent_activity = self._recent_activity[-self._max_activity :]

        self._notify("node_progress", summary)
        return summary

    def append_log(
        self,
        thread_id: str,
        node: str,
        message: str,
        *,
        category: LogCategory = "lifecycle",
        level: LogLevel = "info",
    ) -> dict[str, Any] | None:
        clean_tid = thread_id.strip()
        clean_msg = message.strip()
        if not clean_tid or not clean_msg:
            return None
        now_iso = datetime.now(UTC).isoformat()
        with self._lock:
            state = self._get_or_create(clean_tid, now_iso=now_iso)
            entry = ExecutionLogEntry(
                seq=state.next_seq,
                ts=now_iso,
                node=node or state.current_node,
                category=category,
                level=level,
                message=clean_msg[:1200],
            )
            state.next_seq += 1
            state.updated_at = now_iso
            state.logs.append(entry)
            if len(state.logs) > self._max_logs:
                state.logs = state.logs[-self._max_logs :]
            event_payload = {
                "thread_id": state.thread_id,
                "ticket_id": state.ticket_id,
                "entry": entry.to_dict(),
            }
        self._notify("execution_log", event_payload)
        return event_payload

    def list_live_executions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.summary_dict() for s in reversed(self._threads.values()) if s.active]

    def list_executions(self, *, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._threads.values())
            items.sort(key=lambda s: (1 if s.active else 0, s.updated_at), reverse=True)
            return [s.summary_dict() for s in items[: max(1, min(limit, 100))]]

    def list_recent_activity(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return list(reversed(self._recent_activity[-max(1, min(limit, 50)) :]))

    def get_workspace_path(self, thread_id: str) -> str | None:
        with self._lock:
            state = self._threads.get(thread_id)
            return state.workspace_path if state is not None else None

    def get_execution(self, thread_id: str, *, since_seq: int = 0) -> dict[str, Any] | None:
        with self._lock:
            state = self._threads.get(thread_id)
            if state is None:
                return None
            filtered_logs = [lg.to_dict() for lg in state.logs if lg.seq > since_seq]
            return {
                **state.summary_dict(),
                "workspace_path": state.workspace_path,
                "steps": [step.to_dict() for step in state.steps.values()],
                "logs": filtered_logs,
            }


_ACTIVE_TRACE_CTX: contextvars.ContextVar[tuple[ExecutionTraceTracker, str] | None] = (
    contextvars.ContextVar("batuta_active_execution_trace", default=None)
)


@contextlib.contextmanager
def active_execution_trace(tracker: ExecutionTraceTracker | None, thread_id: str) -> Iterator[None]:
    """Binds an ExecutionTraceTracker + thread_id to the current async/thread context."""
    if tracker is None or not thread_id:
        yield
        return
    token = _ACTIVE_TRACE_CTX.set((tracker, thread_id))
    try:
        yield
    finally:
        _ACTIVE_TRACE_CTX.reset(token)


def emit_trace_log(
    node: str,
    message: str,
    *,
    category: LogCategory = "lifecycle",
    level: LogLevel = "info",
) -> None:
    """Emits a live sub-step log entry if an ExecutionTraceTracker is bound to this context."""
    bound = _ACTIVE_TRACE_CTX.get()
    if bound is None:
        return
    tracker, thread_id = bound
    tracker.append_log(thread_id, node, message, category=category, level=level)


def emit_node_enter(
    node: str,
    *,
    status: str | None = None,
    rank: int | None = None,
    attempt: int | None = None,
    workspace_path: str | None = None,
    detail: str = "",
) -> None:
    """Marks a workflow node as actively running in the bound ExecutionTraceTracker."""
    bound = _ACTIVE_TRACE_CTX.get()
    if bound is None:
        return
    tracker, thread_id = bound
    payload: dict[str, Any] = {
        "thread_id": thread_id,
        "current_node": node,
        "active": True,
        "node_enter": True,
    }
    if status is not None:
        payload["status"] = status
    if rank is not None:
        payload["rank"] = rank
    if attempt is not None:
        payload["attempt"] = attempt
    if workspace_path is not None:
        payload["workspace_path"] = workspace_path
    if detail:
        payload["detail"] = detail
    tracker.record_progress(payload)
