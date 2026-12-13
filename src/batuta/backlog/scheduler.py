import asyncio
import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable
from typing import Any, cast

from batuta.artifacts import TicketArtifactStore
from batuta.backlog.store import BacklogStore, BacklogTicket, TicketQueueStatus
from batuta.execution_trace import ExecutionTraceTracker
from batuta.triage.deduplicator import BacklogDeduplicator
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem, TriageDecision

logger = logging.getLogger(__name__)


def default_worker_concurrency() -> int:
    """Returns default concurrent worker slots: min(N/2, 4) where N is CPU count, floored to 1."""
    return max(1, min((os.cpu_count() or 2) // 2, 4))


class PreemptionCoordinator:
    """Coordinates cooperative lossless Track-B preemption when Track-A features arrive."""

    def __init__(self, backlog_store: BacklogStore | None = None) -> None:
        self.backlog_store = backlog_store
        self._manual_preempt_flag: bool = False

    def trigger_track_a_preemption(self, ticket_id: str | None = None) -> None:
        del ticket_id
        self._manual_preempt_flag = True
        if self.backlog_store is not None:
            try:
                self.backlog_store.set_control_flag("manual_preempt_track_b", "1")
            except Exception:
                pass

    def clear_preemption_flag(self) -> None:
        self._manual_preempt_flag = False
        if self.backlog_store is not None:
            try:
                self.backlog_store.set_control_flag("manual_preempt_track_b", "0")
            except Exception:
                pass

    def should_preempt_track_b(self) -> bool:
        if self.backlog_store is not None:
            try:
                if self.backlog_store.get_control_flag("manual_preempt_track_b") == "1":
                    return True
            except Exception:
                pass
            return bool(self.backlog_store.has_queued_track_a())
        return self._manual_preempt_flag


class DualTrackScheduler:
    """Manages ingestion, deduplication, priority preemption, and LangGraph execution."""

    def __init__(
        self,
        backlog_store: BacklogStore,
        triage_router: TriageRouterAgent,
        deduplicator: BacklogDeduplicator | None = None,
        preemption: PreemptionCoordinator | None = None,
        worker_id: str | None = None,
        lease_ttl_seconds: float = 900.0,
        max_retries: int = 3,
        retry_base_delay_seconds: float = 5.0,
        artifact_store: TicketArtifactStore | None = None,
    ) -> None:
        self.backlog_store = backlog_store
        self.triage_router = triage_router
        self.deduplicator = deduplicator or BacklogDeduplicator()
        self.preemption = preemption or PreemptionCoordinator(backlog_store)
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self.lease_ttl_seconds = lease_ttl_seconds
        self.max_retries = max(0, int(max_retries))
        self.retry_base_delay_seconds = max(0.0, float(retry_base_delay_seconds))
        self.artifact_store = artifact_store
        self._submit_lock = threading.Lock()

    def submit_work_item(self, item: IncomingWorkItem) -> tuple[BacklogTicket, TriageDecision]:
        with self._submit_lock:
            active = self.backlog_store.list_active_for_dedup()
            embedding, match = self.deduplicator.check_candidate(item, cast(Any, active))
            summaries = [
                {
                    "ticket_id": t.ticket_id,
                    "title": t.title,
                    "target_files": t.target_files,
                    "status": t.status,
                }
                for t in active
            ]
            decision = self.triage_router.triage(
                item, dedup_match=match, active_backlog_summaries=summaries
            )
            ticket = self.backlog_store.enqueue(item, decision, embedding)
            if decision.track == "TRACK_A_FEATURE" and not decision.is_duplicate:
                self.preemption.trigger_track_a_preemption(ticket.ticket_id)
            return ticket, decision

    @staticmethod
    def _is_preemption_interrupt(result_state: dict[str, Any]) -> bool:
        if result_state.get("status") == "PAUSED_PREEMPTED":
            return True
        interrupts = result_state.get("__interrupt__") or []
        for intr in interrupts:
            val = getattr(intr, "value", intr)
            if isinstance(val, dict) and val.get("reason") == "PREEMPTED_BY_TRACK_A":
                return True
        return False

    @staticmethod
    def _build_initial_state(ticket: BacklogTicket) -> dict[str, Any]:
        return {
            "task": {
                "ticket_id": ticket.ticket_id,
                "repo_url": ticket.repo_url,
                "base_branch": ticket.base_branch,
                "title": ticket.title,
                "description": ticket.description,
                "target_files": list(ticket.target_files),
                "test_commands": [],
                "lint_commands": [],
                "initial_rank": ticket.assigned_rank,
                "max_attempts": 3,
            },
            "thread_id": ticket.thread_id,
            "sandbox_id": None,
            "branch_name": f"batuta/{ticket.ticket_id}",
            "current_rank": ticket.assigned_rank,
            "attempt_number": 1,
            "hydrated_context": None,
            "patch_result": None,
            "verification_report": None,
            "failure_diagnostics": [],
            "session_annotations": [],
            "retrospective_report": None,
            "status": "INGESTED",
            "pr_url": None,
            "track": ticket.track,
            "priority_score": ticket.priority_score,
            "requires_triage_hitl": ticket.requires_hitl_gate,
            "triage_approved": not ticket.requires_hitl_gate,
        }

    def _finalize_ticket_outcome(
        self,
        ticket: BacklogTicket,
        prior_status: str,
        result_state: dict[str, Any],
        *,
        lease_owner: str | None = None,
    ) -> dict[str, Any]:
        owner = lease_owner or self.worker_id
        if self._is_preemption_interrupt(result_state):
            self.backlog_store.mark_preempted(ticket.ticket_id, expected_worker_id=owner)
            outcome_status = "PAUSED_PREEMPTED"
        elif "__interrupt__" in result_state:
            self.backlog_store.update_status(
                ticket.ticket_id, "ESCALATED_HITL", expected_worker_id=owner
            )
            outcome_status = "ESCALATED_HITL"
        elif result_state.get("pr_url"):
            self.backlog_store.update_status(
                ticket.ticket_id,
                "PR_READY",
                pr_url=result_state["pr_url"],
                expected_worker_id=owner,
            )
            outcome_status = "PR_READY"
        else:
            self.backlog_store.update_status(ticket.ticket_id, "FAILED", expected_worker_id=owner)
            outcome_status = "FAILED"

        return {
            "ticket_id": ticket.ticket_id,
            "track": ticket.track,
            "priority_score": ticket.priority_score,
            "resumed_from_preemption": prior_status == "PAUSED_PREEMPTED",
            "queue_status": outcome_status,
            "pr_url": result_state.get("pr_url"),
            "state": result_state,
        }

    def run_next_ticket(self, graph: Any) -> dict[str, Any] | None:
        self.backlog_store.reap_stale_leases(lease_ttl_seconds=self.lease_ttl_seconds)
        lease_owner = f"{self.worker_id}-{uuid.uuid4().hex[:6]}"
        claimed = self.backlog_store.claim_next_runnable(worker_id=lease_owner)
        if claimed is None:
            return None

        ticket, prior_status = claimed
        if ticket.track == "TRACK_A_FEATURE" and not self.backlog_store.has_queued_track_a():
            self.preemption.clear_preemption_flag()

        config = {"configurable": {"thread_id": ticket.thread_id}}
        try:
            if prior_status == "PAUSED_PREEMPTED":
                from langgraph.types import Command

                result_state: dict[str, Any] = graph.invoke(
                    Command(resume={"action": "RESUME_PREEMPTED"}),
                    config=config,
                )
            else:
                result_state = graph.invoke(self._build_initial_state(ticket), config=config)
        except Exception as exc:
            delay = self.retry_base_delay_seconds * (2**ticket.retry_count)
            requeued, attempts = self.backlog_store.schedule_retry(
                ticket.ticket_id,
                delay,
                max_retries=self.max_retries,
                expected_worker_id=lease_owner,
                restore_status=(
                    "PAUSED_PREEMPTED" if prior_status == "PAUSED_PREEMPTED" else "QUEUED"
                ),
            )
            logger.warning(
                "Sync worker failed for %s (attempt %d/%d, requeued=%s): %s",
                ticket.ticket_id,
                attempts,
                self.max_retries,
                requeued,
                exc,
            )
            raise

        return self._finalize_ticket_outcome(
            ticket, prior_status, result_state, lease_owner=lease_owner
        )

    async def _arun_claimed_ticket(
        self,
        graph: Any,
        ticket: BacklogTicket,
        prior_status: TicketQueueStatus,
        *,
        lease_owner: str | None = None,
        on_node_progress: Callable[[dict[str, Any]], Any] | None = None,
        trace_tracker: ExecutionTraceTracker | None = None,
    ) -> dict[str, Any]:
        owner = lease_owner or ticket.claimed_by or self.worker_id
        if ticket.track == "TRACK_A_FEATURE":
            has_more = await asyncio.to_thread(self.backlog_store.has_queued_track_a)
            if not has_more:
                self.preemption.clear_preemption_flag()

        config = {"configurable": {"thread_id": ticket.thread_id}}
        if prior_status == "PAUSED_PREEMPTED":
            from langgraph.types import Command

            graph_input: Any = Command(resume={"action": "RESUME_PREEMPTED"})
        else:
            graph_input = self._build_initial_state(ticket)

        hb_interval = max(1.0, min(30.0, self.lease_ttl_seconds / 3.0))
        exec_task = asyncio.current_task()
        lease_lost = False

        async def _heartbeat_loop() -> None:
            nonlocal lease_lost
            try:
                while True:
                    await asyncio.sleep(hb_interval)
                    try:
                        ok = await asyncio.to_thread(
                            self.backlog_store.heartbeat_ticket, ticket.ticket_id, owner
                        )
                        if not ok:
                            lease_lost = True
                            logger.warning(
                                "Lost lease for %s (owner=%s); cancelling stale worker execution.",
                                ticket.ticket_id,
                                owner,
                            )
                            if exec_task is not None and not exec_task.done():
                                exec_task.cancel()
                            return
                    except Exception as hb_exc:
                        logger.warning(
                            "Transient heartbeat error for %s (owner=%s): %s",
                            ticket.ticket_id,
                            owner,
                            hb_exc,
                        )
            except asyncio.CancelledError:
                pass

        def _emit_progress(
            *,
            current_node: str,
            status: str,
            active: bool = True,
            rank: int | None = None,
            attempt: int | None = None,
            detail: str = "",
        ) -> None:
            if on_node_progress is None:
                return
            try:
                on_node_progress(
                    {
                        "thread_id": ticket.thread_id,
                        "ticket_id": ticket.ticket_id,
                        "title": ticket.title,
                        "track": ticket.track,
                        "worker_id": self.worker_id,
                        "current_node": current_node,
                        "status": status,
                        "rank": rank,
                        "attempt": attempt,
                        "active": active,
                        "detail": detail,
                    }
                )
            except Exception as cb_exc:
                logger.debug("on_node_progress callback raised error: %s", cb_exc)

        hb_task = asyncio.create_task(_heartbeat_loop())
        last_node = "ingest_task"
        _emit_progress(
            current_node="ingest_task",
            status="IN_PROGRESS",
            active=True,
            rank=ticket.assigned_rank,
            attempt=1,
        )
        try:
            if (
                on_node_progress is not None
                and hasattr(graph, "astream")
                and hasattr(graph, "aget_state")
            ):
                async for event in graph.astream(graph_input, config=config):
                    if isinstance(event, dict):
                        for node_name, node_out in event.items():
                            if node_name == "__interrupt__":
                                continue
                            last_node = str(node_name)
                            st = (
                                str(node_out.get("status") or "RUNNING")
                                if isinstance(node_out, dict)
                                else "RUNNING"
                            )
                            rk = (
                                node_out.get("current_rank") if isinstance(node_out, dict) else None
                            )
                            att = (
                                node_out.get("attempt_number")
                                if isinstance(node_out, dict)
                                else None
                            )
                            _emit_progress(
                                current_node=last_node,
                                status=st,
                                active=True,
                                rank=rk,
                                attempt=att,
                            )
                snapshot = await graph.aget_state(config)
                result_state: dict[str, Any] = dict(getattr(snapshot, "values", None) or {})
                if getattr(snapshot, "next", None):
                    intrs: list[Any] = []
                    for task_info in getattr(snapshot, "tasks", []) or []:
                        intrs.extend(getattr(task_info, "interrupts", []) or [])
                    if intrs:
                        result_state["__interrupt__"] = intrs
            elif hasattr(graph, "ainvoke"):
                result_state = await graph.ainvoke(graph_input, config=config)
            else:
                result_state = await asyncio.to_thread(graph.invoke, graph_input, config)
        except asyncio.CancelledError:
            if not lease_lost:
                restore: TicketQueueStatus = (
                    "PAUSED_PREEMPTED" if prior_status == "PAUSED_PREEMPTED" else "QUEUED"
                )
                try:
                    await asyncio.shield(
                        asyncio.to_thread(
                            self.backlog_store.update_status,
                            ticket.ticket_id,
                            restore,
                            expected_worker_id=owner,
                        )
                    )
                except Exception as rel_exc:
                    logger.warning(
                        "Failed to release cancelled ticket %s back to %s: %s",
                        ticket.ticket_id,
                        restore,
                        rel_exc,
                    )
            raise
        except Exception as exc:
            delay = self.retry_base_delay_seconds * (2**ticket.retry_count)
            requeued = False
            attempts = ticket.retry_count + 1
            try:
                requeued, attempts = await asyncio.to_thread(
                    self.backlog_store.schedule_retry,
                    ticket.ticket_id,
                    delay,
                    max_retries=self.max_retries,
                    expected_worker_id=owner,
                    restore_status=(
                        "PAUSED_PREEMPTED" if prior_status == "PAUSED_PREEMPTED" else "QUEUED"
                    ),
                )
            except Exception as db_exc:
                logger.warning(
                    "Failed to record retry for %s after worker error: %s",
                    ticket.ticket_id,
                    db_exc,
                )
            if self.artifact_store is not None:
                try:
                    await asyncio.to_thread(
                        self.artifact_store.record_error,
                        ticket.ticket_id,
                        phase=last_node,
                        error_message=str(exc),
                        attempt=attempts,
                        extra={"requeued": requeued, "max_retries": self.max_retries},
                    )
                except Exception as art_exc:
                    logger.debug("Failed to persist worker error artifact: %s", art_exc)
            logger.warning(
                "Worker execution failed for %s (attempt %d/%d, requeued=%s): %s",
                ticket.ticket_id,
                attempts,
                self.max_retries,
                requeued,
                exc,
            )
            _emit_progress(
                current_node="error",
                status="RETRY_SCHEDULED" if requeued else "FAILED",
                active=False,
                detail=str(exc),
            )
            return {
                "ticket_id": ticket.ticket_id,
                "track": ticket.track,
                "priority_score": ticket.priority_score,
                "resumed_from_preemption": prior_status == "PAUSED_PREEMPTED",
                "queue_status": "RETRY_SCHEDULED" if requeued else "FAILED",
                "retry_count": attempts,
                "error": str(exc),
                "pr_url": None,
                "state": {},
            }
        finally:
            hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)

        try:
            outcome = await asyncio.to_thread(
                self._finalize_ticket_outcome,
                ticket,
                prior_status,
                result_state,
                lease_owner=owner,
            )
            _emit_progress(
                current_node="completed",
                status=str(outcome.get("queue_status") or "DONE"),
                active=False,
                detail=str(outcome.get("pr_url") or ""),
            )
            return outcome
        except Exception as fin_exc:
            _emit_progress(
                current_node="failed",
                status="FAILED",
                active=False,
                detail=str(fin_exc),
            )
            logger.warning(
                "Failed to finalize ticket %s outcome in store: %s", ticket.ticket_id, fin_exc
            )
            return {
                "ticket_id": ticket.ticket_id,
                "track": ticket.track,
                "priority_score": ticket.priority_score,
                "resumed_from_preemption": prior_status == "PAUSED_PREEMPTED",
                "queue_status": "FAILED",
                "error": str(fin_exc),
                "pr_url": result_state.get("pr_url"),
                "state": result_state,
            }

    async def arun_next_ticket(self, graph: Any) -> dict[str, Any] | None:
        """Async ticket runner compatible with async-only checkpointers like AsyncPostgresSaver."""
        await asyncio.to_thread(
            self.backlog_store.reap_stale_leases, lease_ttl_seconds=self.lease_ttl_seconds
        )
        lease_owner = f"{self.worker_id}-{uuid.uuid4().hex[:6]}"
        claimed = await asyncio.to_thread(
            self.backlog_store.claim_next_runnable, worker_id=lease_owner
        )
        if claimed is None:
            return None

        ticket, prior_status = claimed
        return await self._arun_claimed_ticket(graph, ticket, prior_status, lease_owner=lease_owner)


async def run_worker_loop(
    scheduler: DualTrackScheduler,
    graph: Any,
    *,
    poll_interval: float = 2.0,
    max_cycles: int | None = None,
    concurrency: int | None = None,
    on_cycle_complete: Callable[[dict[str, Any]], Any] | None = None,
    on_node_progress: Callable[[dict[str, Any]], Any] | None = None,
    trace_tracker: ExecutionTraceTracker | None = None,
) -> list[dict[str, Any]]:
    """Continuously drains queued Track A/B tickets with bounded async concurrency."""
    slots = max(
        1,
        int(concurrency if concurrency is not None else default_worker_concurrency()),
    )
    outcomes: list[dict[str, Any]] = []
    completed_count = 0
    in_flight: set[asyncio.Task[dict[str, Any]]] = set()
    try:
        while max_cycles is None or completed_count < max_cycles:
            if len(in_flight) < slots and (
                max_cycles is None or completed_count + len(in_flight) < max_cycles
            ):
                try:
                    await asyncio.to_thread(
                        scheduler.backlog_store.reap_stale_leases,
                        lease_ttl_seconds=scheduler.lease_ttl_seconds,
                    )
                except Exception as reap_exc:
                    logger.warning("Failed to reap stale worker leases: %s", reap_exc)
            while len(in_flight) < slots and (
                max_cycles is None or completed_count + len(in_flight) < max_cycles
            ):
                slot_owner = f"{scheduler.worker_id}-{uuid.uuid4().hex[:6]}"
                claimed = await asyncio.to_thread(
                    scheduler.backlog_store.claim_next_runnable,
                    worker_id=slot_owner,
                )
                if claimed is None:
                    break
                ticket, prior_status = claimed
                task = asyncio.create_task(
                    scheduler._arun_claimed_ticket(
                        graph,
                        ticket,
                        prior_status,
                        lease_owner=slot_owner,
                        on_node_progress=on_node_progress,
                    )
                )
                in_flight.add(task)

            if not in_flight:
                await asyncio.sleep(poll_interval)
                continue

            done, in_flight = await asyncio.wait(
                in_flight,
                timeout=poll_interval,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for finished in done:
                try:
                    outcome = finished.result()
                except asyncio.CancelledError:
                    continue
                except Exception as task_exc:
                    logger.warning("Worker task exited with unhandled error: %s", task_exc)
                    continue
                completed_count += 1
                if max_cycles is not None:
                    outcomes.append(outcome)
                if on_cycle_complete is not None:
                    try:
                        on_cycle_complete(outcome)
                    except Exception as cb_exc:
                        logger.warning("on_cycle_complete callback raised error: %s", cb_exc)
    except asyncio.CancelledError:
        pass
    finally:
        for pending in in_flight:
            pending.cancel()
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)
    return outcomes
