import asyncio
import json
import logging
import subprocess
import uuid
from pathlib import Path
from typing import Any, Literal

from langgraph.types import Command
from pydantic import ValidationError

from batuta import __version__ as BATUTA_VERSION
from batuta.artifacts import TicketArtifactStore
from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.execution_trace import ExecutionTraceTracker
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.notifications import InterruptNotifier
from batuta.graph.state import HumanApprovalDecision, InterruptReviewPayload
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.prompts import format_interrupt_for_modality
from batuta.telemetry.store import TelemetryStore
from batuta.triage.schemas import IncomingWorkItem
from batuta.vcs.git_safe import parse_porcelain_changes, safe_host_git_cmd

logger = logging.getLogger(__name__)


class BatutaControlService:
    """Transport-agnostic control plane service backing MCP stdio, HTTP/SSE, and Mobile PWA."""

    def __init__(
        self,
        *,
        graph: Any,
        backlog_store: BacklogStore,
        scheduler: DualTrackScheduler,
        knowledge_store: KnowledgeStore,
        telemetry_store: TelemetryStore,
        audit_log: GovernanceAuditLog,
        notifier: InterruptNotifier | None = None,
        worker_enabled: bool = False,
        worker_concurrency: int = 0,
        repo_path: str = ".",
        artifact_store: TicketArtifactStore | None = None,
        trace_tracker: ExecutionTraceTracker | None = None,
    ) -> None:
        self.graph = graph
        self.backlog_store = backlog_store
        self.scheduler = scheduler
        self.knowledge_store = knowledge_store
        self.telemetry_store = telemetry_store
        self.audit_log = audit_log
        self.notifier = notifier
        self.worker_enabled = bool(worker_enabled)
        self.worker_concurrency = max(0, int(worker_concurrency))
        self.repo_path = str(repo_path or ".")
        self.artifact_store = artifact_store or getattr(scheduler, "artifact_store", None)
        self.trace_tracker = trace_tracker or ExecutionTraceTracker()
        self.trace_tracker.add_listener(
            lambda evt_type, payload: self.publish_event(evt_type, payload, relay_cluster=False)
        )
        self._tracked_threads: set[str] = set()
        self._event_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self._instance_id: str = uuid.uuid4().hex
        self._resuming_threads: set[str] = set()
        self._live_executions: dict[str, dict[str, Any]] = {}
        self._recent_activity: list[dict[str, Any]] = []

    def set_worker_pool_status(self, *, enabled: bool, concurrency: int) -> None:
        """Records embedded background worker pool configuration for dashboard visibility."""
        self.worker_enabled = bool(enabled)
        self.worker_concurrency = max(0, int(concurrency)) if enabled else 0

    def record_execution_progress(self, payload: dict[str, Any]) -> None:
        """Tracks active workflow node transitions and broadcasts live SSE node_progress events."""
        self.trace_tracker.record_progress(payload)

    async def _aread_checkpoint_values(self, thread_id: str) -> tuple[dict[str, Any], bool]:
        """Reads latest LangGraph checkpoint values and paused state safely."""
        cfg = {"configurable": {"thread_id": thread_id}}
        snapshot = None
        try:
            if hasattr(self.graph, "aget_state"):
                snapshot = await self.graph.aget_state(cfg)
            elif hasattr(self.graph, "get_state"):
                snapshot = await asyncio.to_thread(self.graph.get_state, cfg)
        except Exception as exc:
            logger.debug("Failed to load checkpoint state for %s: %s", thread_id, exc)
        if snapshot is None:
            return {}, False
        values = dict(getattr(snapshot, "values", None) or {})
        is_paused = bool(getattr(snapshot, "next", None))
        return values, is_paused

    @staticmethod
    def _synthesize_steps_from_values(
        values: dict[str, Any], *, is_paused: bool
    ) -> list[dict[str, Any]]:
        """Derives per-stage statuses from a historical checkpoint when live trace is absent."""
        steps: list[dict[str, Any]] = []
        if values.get("hydrated_context") is not None:
            steps.append({"node": "hydrate_context", "status": "completed"})
        if values.get("triage_approved") or values.get("requires_triage_hitl"):
            t_status = (
                "paused"
                if (is_paused and values.get("hitl_stage") == "TRIAGE_GOVERNANCE")
                else "completed"
            )
            steps.append({"node": "triage_governance_gate", "status": t_status})
        if values.get("deliberation_result") or values.get("implementation_spec"):
            d_status = (
                "paused"
                if (
                    is_paused and values.get("hitl_stage") in ("DEBATE_DEADLOCK", "BREAKING_CHANGE")
                )
                else "completed"
            )
            steps.append({"node": "run_deliberation", "status": d_status})
        if values.get("sandbox_id") or values.get("workspace_path") or values.get("patch_result"):
            steps.append({"node": "provision_sandbox", "status": "completed"})
        if values.get("patch_result") is not None:
            pr = values.get("patch_result") or {}
            p_status = "completed" if pr.get("ready_for_verification", True) else "failed"
            steps.append({"node": "run_implementer", "status": p_status})
        if values.get("verification_report") is not None:
            vr = values.get("verification_report") or {}
            v_status = (
                "completed"
                if vr.get("overall_passed")
                else (
                    "paused"
                    if (is_paused and values.get("hitl_stage") == "VERIFICATION")
                    else "failed"
                )
            )
            steps.append({"node": "run_verification", "status": v_status})
        if values.get("peer_review_result") is not None:
            rev = values.get("peer_review_result") or {}
            r_status = "completed" if rev.get("approved") else "failed"
            steps.append({"node": "run_peer_review", "status": r_status})
        if values.get("policy_gate_approved") or values.get("hitl_stage") == "POST_PATCH_POLICY":
            pg_status = (
                "paused"
                if (is_paused and values.get("hitl_stage") == "POST_PATCH_POLICY")
                else "completed"
            )
            steps.append({"node": "post_patch_policy_gate", "status": pg_status})
        if values.get("pr_url"):
            steps.append({"node": "publish_draft_pr", "status": "completed"})
        if values.get("retrospective_report") is not None:
            steps.append({"node": "run_retrospective", "status": "completed"})
        return steps

    async def alist_executions(self, *, limit: int = 30) -> dict[str, Any]:
        """Lists active and recent worker executions merged with recent backlog history."""
        traced = self.trace_tracker.list_executions(limit=limit)
        seen_threads = {item["thread_id"] for item in traced}

        def _load_recent_tickets() -> list[dict[str, Any]]:
            tickets = self.backlog_store.list_tickets(limit=limit)
            extras: list[dict[str, Any]] = []
            for t in tickets:
                if t.thread_id in seen_threads:
                    continue
                extras.append(
                    {
                        "thread_id": t.thread_id,
                        "ticket_id": t.ticket_id,
                        "title": t.title,
                        "track": t.track,
                        "worker_id": t.claimed_by or "history",
                        "current_node": (
                            "hitl_escalation"
                            if t.status == "ESCALATED_HITL"
                            else ("publish_draft_pr" if t.pr_url else t.status.lower())
                        ),
                        "status": t.status,
                        "rank": t.assigned_rank,
                        "attempt": None,
                        "detail": t.pr_url or "",
                        "active": t.status == "IN_PROGRESS",
                        "started_at": t.created_at,
                        "updated_at": t.updated_at,
                        "log_count": 0,
                        "last_seq": 0,
                        "step_statuses": {},
                    }
                )
            return extras

        historical = await asyncio.to_thread(_load_recent_tickets)
        combined = [*traced, *historical][: max(1, min(limit, 100))]
        return {
            "worker_pool": {
                "enabled": self.worker_enabled,
                "concurrency": self.worker_concurrency,
            },
            "executions": combined,
        }

    async def aget_execution_detail(self, thread_id: str, *, since_seq: int = 0) -> dict[str, Any]:
        """Returns step timeline, live sub-step logs, and per-step artifacts for a thread."""
        traced = self.trace_tracker.get_execution(thread_id, since_seq=since_seq)
        values, is_paused = await self._aread_checkpoint_values(thread_id)
        ticket_id = str(
            (traced or {}).get("ticket_id")
            or (values.get("task") or {}).get("ticket_id")
            or thread_id.removeprefix("batuta-")
        )

        def _load_meta() -> tuple[Any, list[dict[str, Any]]]:
            ticket = self.backlog_store.get_ticket(ticket_id)
            events = [e.model_dump() for e in self.audit_log.list_events(ticket_id=ticket_id)]
            return ticket, events

        ticket, attestations = await asyncio.to_thread(_load_meta)
        synthesized_steps = self._synthesize_steps_from_values(values, is_paused=is_paused)

        if traced is not None:
            # Merge checkpoint step statuses with live trace steps (live trace wins)
            step_by_node = {s["node"]: s for s in synthesized_steps}
            for s in traced["steps"]:
                step_by_node[s["node"]] = s
            merged_steps = list(step_by_node.values())
            execution_meta = {**traced, "steps": merged_steps}
            if not execution_meta.get("title") and ticket is not None:
                execution_meta["title"] = ticket.title
            if not execution_meta.get("track") and ticket is not None:
                execution_meta["track"] = ticket.track
        else:
            execution_meta = {
                "thread_id": thread_id,
                "ticket_id": ticket_id,
                "title": (
                    ticket.title
                    if ticket is not None
                    else str((values.get("task") or {}).get("title") or "")
                ),
                "track": ticket.track if ticket is not None else str(values.get("track") or ""),
                "worker_id": (ticket.claimed_by if ticket and ticket.claimed_by else "checkpoint"),
                "current_node": (
                    "hitl_escalation"
                    if is_paused
                    else (
                        synthesized_steps[-1]["node"]
                        if synthesized_steps
                        else str(values.get("status") or "UNKNOWN")
                    )
                ),
                "status": str(
                    values.get("status") or (ticket.status if ticket is not None else "UNKNOWN")
                ),
                "rank": values.get("current_rank")
                or (ticket.assigned_rank if ticket is not None else None),
                "attempt": values.get("attempt_number"),
                "detail": str(values.get("pr_url") or (ticket.pr_url if ticket else "") or ""),
                "active": bool(ticket is not None and ticket.status == "IN_PROGRESS"),
                "started_at": ticket.created_at if ticket is not None else "",
                "updated_at": ticket.updated_at if ticket is not None else "",
                "log_count": 0,
                "last_seq": 0,
                "steps": synthesized_steps,
                "logs": [],
            }

        patch_res = values.get("patch_result") or {}
        unresolved_blockers = (
            list(patch_res.get("unresolved_blockers") or []) if isinstance(patch_res, dict) else []
        )
        artifacts = {
            "task": values.get("task"),
            "hydrated_context": values.get("hydrated_context"),
            "deliberation_result": values.get("deliberation_result"),
            "implementation_spec": values.get("implementation_spec"),
            "test_plan": values.get("test_plan"),
            "design_audit_verdict": values.get("design_audit_verdict"),
            "sandbox_id": values.get("sandbox_id"),
            "branch_name": values.get("branch_name"),
            "patch_result": patch_res if isinstance(patch_res, dict) and patch_res else None,
            "verification_report": values.get("verification_report"),
            "peer_review_result": values.get("peer_review_result"),
            "retrospective_report": values.get("retrospective_report"),
            "unresolved_blockers": unresolved_blockers,
            "failure_diagnostics": list(values.get("failure_diagnostics") or []),
            "git_diff": values.get("latest_git_diff") or "",
            "pr_url": values.get("pr_url") or (ticket.pr_url if ticket else None),
            "hitl_stage": values.get("hitl_stage"),
            "attestations": attestations,
        }
        return {"execution": execution_meta, "artifacts": artifacts}

    async def aget_live_workspace_diff(self, thread_id: str) -> dict[str, Any]:
        """Returns live git diff/changed files from an active sandbox workspace, or checkpoint fallback."""
        values, _ = await self._aread_checkpoint_values(thread_id)
        ws_candidate = self.trace_tracker.get_workspace_path(thread_id) or values.get(
            "workspace_path"
        )

        def _read_live() -> dict[str, Any] | None:
            if not ws_candidate:
                return None
            ws = Path(str(ws_candidate))
            if not ws.is_dir() or not (ws / ".git").exists():
                return None
            tracked, untracked = parse_porcelain_changes(ws)
            diff_proc = subprocess.run(
                safe_host_git_cmd(ws, "diff", "--no-ext-diff", "--no-textconv", "HEAD"),
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            diff_text = diff_proc.stdout if diff_proc.returncode == 0 else ""
            if len(diff_text) > 65536:
                diff_text = diff_text[:65536] + "\n...(diff truncated at 64KB)..."
            return {
                "thread_id": thread_id,
                "source": "live_workspace",
                "changed_files": list(dict.fromkeys([*tracked, *untracked])),
                "tracked_files": tracked,
                "untracked_files": untracked,
                "git_diff": diff_text,
            }

        live = await asyncio.to_thread(_read_live)
        if live is not None:
            return live

        patch_res = values.get("patch_result") or {}
        changed: list[str] = []
        if isinstance(patch_res, dict):
            changed = list(
                dict.fromkeys(
                    [
                        *(patch_res.get("modified_files") or []),
                        *(patch_res.get("added_test_files") or []),
                    ]
                )
            )
        return {
            "thread_id": thread_id,
            "source": "checkpoint",
            "changed_files": changed,
            "tracked_files": changed,
            "untracked_files": [],
            "git_diff": str(values.get("latest_git_diff") or ""),
        }

    async def aget_decisions(self, *, limit: int = 50) -> dict[str, Any]:
        """Returns recent governance/HITL decisions (newest first) enriched with ticket outcomes."""

        def _load() -> list[dict[str, Any]]:
            events = list(reversed(self.audit_log.list_events()))[: max(1, min(limit, 200))]
            out: list[dict[str, Any]] = []
            for ev in events:
                rec = ev.model_dump()
                ticket = self.backlog_store.get_ticket(ev.ticket_id)
                rec["ticket_title"] = ticket.title if ticket else ""
                rec["ticket_status"] = ticket.status if ticket else None
                rec["pr_url"] = ticket.pr_url if ticket else None
                out.append(rec)
            return out

        decisions = await asyncio.to_thread(_load)
        return {"decisions": decisions, "total": len(decisions)}

    def get_activity_snapshot(self) -> dict[str, Any]:
        """Returns currently executing threads (with active workflow node) and recent activity."""
        return {
            "worker_pool": {
                "enabled": self.worker_enabled,
                "concurrency": self.worker_concurrency,
            },
            "live_executions": self.trace_tracker.list_live_executions(),
            "recent_activity": self.trace_tracker.list_recent_activity(limit=20),
        }

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        """Registers an async queue to receive live control-plane events for SSE streaming."""
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        self._event_subscribers.add(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._event_subscribers.discard(q)

    def _fanout_local(self, message: dict[str, Any]) -> None:
        event_type = str(message.get("event") or "message")
        for q in list(self._event_subscribers):
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                logger.debug("Dropping SSE event %s for saturated subscriber queue", event_type)

    def _relay_cluster_event(self, event_type: str, data: dict[str, Any]) -> None:
        if hasattr(self.backlog_store, "notify_event"):
            try:
                payload_with_origin = {**data, "_origin": self._instance_id}
                self.backlog_store.notify_event(event_type, payload_with_origin)
            except Exception as exc:
                logger.warning("PostgreSQL NOTIFY relay failed for %s: %s", event_type, exc)

    def publish_event(
        self,
        event_type: str,
        data: dict[str, Any],
        *,
        relay_cluster: bool = True,
    ) -> None:
        """Broadcasts an event safely across threads to active SSE subscribers and PG LISTEN/NOTIFY."""
        message = {"event": event_type, "data": data}
        running_loop: asyncio.AbstractEventLoop | None = None
        try:
            running_loop = asyncio.get_running_loop()
            self._event_loop = running_loop
        except RuntimeError:
            running_loop = None

        if running_loop is not None:
            self._fanout_local(message)
            if relay_cluster and hasattr(self.backlog_store, "notify_event"):
                # Offload blocking psycopg pg_notify so the event loop is never stalled
                running_loop.create_task(
                    asyncio.to_thread(self._relay_cluster_event, event_type, data)
                )
        else:
            if self._event_loop is not None and not self._event_loop.is_closed():
                try:
                    self._event_loop.call_soon_threadsafe(self._fanout_local, message)
                except RuntimeError:
                    pass
            else:
                self._fanout_local(message)
            if relay_cluster:
                self._relay_cluster_event(event_type, data)

    async def listen_cluster_events(
        self,
        postgres_dsn: str,
        channel: str = "batuta_events",
    ) -> None:
        """Relays PostgreSQL LISTEN/NOTIFY cluster events onto local SSE queues with backoff reconnect."""
        import psycopg

        if not channel.replace("_", "").isalnum():
            raise ValueError(f"Invalid PostgreSQL LISTEN channel: {channel}")
        backoff = 1.0
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    postgres_dsn, autocommit=True
                ) as conn:
                    await conn.execute(f"LISTEN {channel}")
                    backoff = 1.0
                    async for notify in conn.notifies():
                        try:
                            payload = json.loads(notify.payload)
                            evt_type = str(payload.get("event") or "cluster_event")
                            evt_data = payload.get("data")
                            if isinstance(evt_data, dict):
                                if evt_data.get("_origin") == self._instance_id:
                                    continue
                                clean_data = {k: v for k, v in evt_data.items() if k != "_origin"}
                                self.publish_event(evt_type, clean_data, relay_cluster=False)
                        except Exception as exc:
                            logger.debug("Ignoring malformed cluster NOTIFY payload: %s", exc)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(
                    "PostgreSQL LISTEN loop disconnected (%s); reconnecting in %.1fs",
                    exc,
                    backoff,
                )
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    return
                backoff = min(30.0, backoff * 2.0)

    def register_thread(self, thread_id: str) -> None:
        self._tracked_threads.add(thread_id)

    def _all_known_thread_ids(self) -> list[str]:
        ids = set(self._tracked_threads)
        for ticket in self.backlog_store.list_active_for_dedup():
            ids.add(ticket.thread_id)
        checkpointer = getattr(self.graph, "checkpointer", None)
        if checkpointer is not None and hasattr(checkpointer, "list_thread_ids"):
            try:
                ids.update(checkpointer.list_thread_ids())
            except Exception as exc:
                logger.debug("Failed to list checkpointer thread IDs: %s", exc)
        return sorted(ids)

    def _extract_interrupt_payload(self, thread_id: str) -> InterruptReviewPayload | None:
        try:
            snapshot = self.graph.get_state({"configurable": {"thread_id": thread_id}})
        except Exception:
            return None
        return self._payload_from_snapshot(snapshot)

    async def _aextract_interrupt_payload(self, thread_id: str) -> InterruptReviewPayload | None:
        try:
            snapshot = await self.graph.aget_state({"configurable": {"thread_id": thread_id}})
        except Exception:
            return await asyncio.to_thread(self._extract_interrupt_payload, thread_id)
        return self._payload_from_snapshot(snapshot)

    @staticmethod
    def _payload_from_snapshot(snapshot: Any) -> InterruptReviewPayload | None:
        if not snapshot or not getattr(snapshot, "next", None):
            return None
        for task_info in getattr(snapshot, "tasks", []) or []:
            for intr in getattr(task_info, "interrupts", []) or []:
                val = getattr(intr, "value", intr)
                if isinstance(val, dict) and "trigger_reason" in val and "risk_level" in val:
                    try:
                        return InterruptReviewPayload(**val)
                    except (ValidationError, TypeError, ValueError) as exc:
                        logger.debug("Skipping malformed HITL interrupt payload: %s", exc)
        return None

    @staticmethod
    def _parse_modality(arguments: dict[str, Any]) -> Literal["cli", "mobile", "voice"]:
        modality_raw = str(arguments.get("modality") or "cli")
        if modality_raw == "mobile":
            return "mobile"
        if modality_raw == "voice":
            return "voice"
        return "cli"

    @staticmethod
    def _build_audit_bundle(
        uri: str,
        ticket_id: str,
        ticket: Any,
        values: dict[str, Any],
        events: list[Any],
        *,
        telemetry_spans: list[dict[str, Any]] | None = None,
        disk_artifacts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        disk_phases = (disk_artifacts or {}).get("phases") or {}
        patch_res = values.get("patch_result") or disk_phases.get("patch_result") or {}
        unresolved_blockers = (
            list(patch_res.get("unresolved_blockers") or []) if isinstance(patch_res, dict) else []
        )
        delib_res = values.get("deliberation_result") or disk_phases.get("deliberation_result")
        if delib_res is None and disk_phases.get("deliberation_turns"):
            delib_res = {
                "ticket_id": ticket_id,
                "converged": False,
                "turns_used": len(disk_phases["deliberation_turns"]),
                "transcript": disk_phases["deliberation_turns"],
                "partial": True,
            }
        git_diff = values.get("latest_git_diff") or (disk_artifacts or {}).get("workspace_diff")
        run_error = disk_phases.get("run_error")
        return {
            "uri": uri,
            "ticket_id": ticket_id,
            "ticket": ticket.model_dump(exclude={"embedding"}) if ticket else None,
            "workflow_status": values.get("status") or (ticket.status if ticket else None),
            "current_rank": values.get("current_rank"),
            "attempt_number": values.get("attempt_number"),
            "hitl_stage": values.get("hitl_stage"),
            "circuit_breaker_error": values.get("circuit_breaker_error"),
            "run_error": run_error,
            "hydrated_context": (
                values.get("hydrated_context") or disk_phases.get("hydrated_context")
            ),
            "deliberation_result": delib_res,
            "implementation_spec": (
                values.get("implementation_spec") or disk_phases.get("implementation_spec")
            ),
            "test_plan": values.get("test_plan") or disk_phases.get("test_plan"),
            "design_audit_verdict": (
                values.get("design_audit_verdict") or disk_phases.get("design_audit_verdict")
            ),
            "patch_result": patch_res if patch_res else None,
            "peer_review_result": (
                values.get("peer_review_result") or disk_phases.get("peer_review_result")
            ),
            "verification_report": (
                values.get("verification_report") or disk_phases.get("verification_report")
            ),
            "retrospective_report": (
                values.get("retrospective_report") or disk_phases.get("retrospective_report")
            ),
            "session_annotations": list(values.get("session_annotations") or []),
            "unresolved_blockers": unresolved_blockers,
            "failure_diagnostics": list(values.get("failure_diagnostics") or []),
            "git_diff": git_diff,
            "pr_url": values.get("pr_url") or (ticket.pr_url if ticket else None),
            "telemetry_spans": list(telemetry_spans or []),
            "disk_artifacts": (
                {
                    "artifact_dir": (disk_artifacts or {}).get("artifact_dir"),
                    "files": (disk_artifacts or {}).get("files") or [],
                }
                if disk_artifacts
                else {"artifact_dir": None, "files": []}
            ),
            "attestations": [r.model_dump() for r in events],
        }

    def _load_ticket_telemetry_spans(
        self, ticket_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        list_fn = getattr(self.telemetry_store, "list_spans", None)
        if not callable(list_fn):
            return []
        try:
            spans = list_fn(ticket_id=ticket_id, limit=limit)
            return [s.model_dump() if hasattr(s, "model_dump") else dict(s) for s in spans]
        except Exception as exc:
            logger.debug("Failed to load telemetry spans for %s: %s", ticket_id, exc)
            return []

    def _load_disk_artifacts(self, ticket_id: str) -> dict[str, Any] | None:
        if self.artifact_store is None:
            return None
        try:
            return self.artifact_store.load_ticket_artifacts(ticket_id)
        except Exception as exc:
            logger.debug("Failed to load disk artifacts for %s: %s", ticket_id, exc)
            return None

    async def alist_tickets(self, *, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Returns all backlog tickets across all statuses (newest updated first)."""

        def _load() -> list[dict[str, Any]]:
            bounded = max(1, min(int(limit), 200))
            tickets = self.backlog_store.list_tickets(status=status, limit=bounded)
            out: list[dict[str, Any]] = []
            for t in tickets:
                rec = t.model_dump(exclude={"embedding"})
                art = self._load_disk_artifacts(t.ticket_id)
                if art:
                    rec["artifact_files_count"] = len(art.get("files") or [])
                    err = (art.get("phases") or {}).get("run_error")
                    if isinstance(err, dict):
                        rec["last_error"] = str(err.get("error") or "")[:300]
                        rec["last_error_phase"] = str(err.get("phase") or "")
                else:
                    rec["artifact_files_count"] = 0
                out.append(rec)
            out.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
            return out

        items = await asyncio.to_thread(_load)
        return {"tickets": items, "total": len(items)}

    @staticmethod
    def _validate_and_build_decision(
        arguments: dict[str, Any],
    ) -> tuple[str, HumanApprovalDecision]:
        thread_id = str(arguments.get("thread_id") or "")
        action = str(arguments.get("action") or "")
        reviewer = str(arguments.get("reviewer_identity") or "").strip()
        feedback = arguments.get("feedback")

        if not reviewer:
            raise ValueError("reviewer_identity is required and must be non-empty.")
        if action not in ("APPROVE", "REVISE", "ABORT"):
            raise ValueError(f"Invalid action: {action}")
        if action == "REVISE" and not (feedback and str(feedback).strip()):
            raise ValueError("feedback is required when action is REVISE.")

        decision = HumanApprovalDecision(
            thread_id=thread_id,
            decision=action,  # type: ignore[arg-type]
            reviewer_identity=reviewer,
            revision_instructions=str(feedback) if feedback is not None else None,
        )
        return thread_id, decision

    def _finalize_human_decision(self, thread_id: str, resumed: dict[str, Any]) -> dict[str, Any]:
        ticket_id = (resumed.get("task") or {}).get("ticket_id") or thread_id.removeprefix(
            "batuta-"
        )
        if self.backlog_store.get_ticket(ticket_id) is not None:
            resumed_status = resumed.get("status")
            if "__interrupt__" in resumed or resumed_status in (
                "ESCALATED_HITL",
                "CIRCUIT_BREAKER_TRIPPED",
            ):
                self.backlog_store.update_status(ticket_id, "ESCALATED_HITL")
            elif resumed.get("pr_url"):
                self.backlog_store.update_status(ticket_id, "PR_READY", pr_url=resumed["pr_url"])
            elif resumed_status == "FAILED":
                self.backlog_store.update_status(ticket_id, "FAILED")
            elif resumed_status == "RETROSPECTIVE_COMPLETE":
                self.backlog_store.update_status(ticket_id, "PR_READY")

        attestations = resumed.get("attestation_records") or []
        latest_hash = attestations[-1]["attestation_sha256"] if attestations else None
        re_interrupted = "__interrupt__" in resumed
        trigger_reason: str | None = None
        if re_interrupted:
            raw_intrs = resumed.get("__interrupt__")
            intr_list = raw_intrs if isinstance(raw_intrs, (list, tuple)) else [raw_intrs]
            for intr in intr_list:
                val = getattr(intr, "value", intr)
                if isinstance(val, dict) and val.get("trigger_reason"):
                    trigger_reason = str(val["trigger_reason"])
                    break
        out = {
            "thread_id": thread_id,
            "ticket_id": ticket_id,
            "status": resumed.get("status"),
            "pr_url": resumed.get("pr_url"),
            "re_interrupted": re_interrupted,
            "trigger_reason": trigger_reason,
            "attestation_sha256": latest_hash,
        }
        self.publish_event("decision_submitted", out)
        return out

    async def _aall_known_thread_ids(self) -> list[str]:
        ids = set(await asyncio.to_thread(self._all_known_thread_ids))
        checkpointer = getattr(self.graph, "checkpointer", None)
        if (
            checkpointer is not None
            and not hasattr(checkpointer, "list_thread_ids")
            and hasattr(checkpointer, "alist")
        ):
            try:
                async for tup in checkpointer.alist(None):
                    cfg = getattr(tup, "config", None) or {}
                    tid = (cfg.get("configurable") or {}).get("thread_id")
                    if tid:
                        ids.add(str(tid))
            except Exception as exc:
                logger.debug("Async checkpointer alist() failed: %s", exc)
        return sorted(ids)

    async def _acollect_pending_approvals(self) -> list[InterruptReviewPayload]:
        thread_ids = await self._aall_known_thread_ids()
        if not thread_ids:
            return []
        sem = asyncio.Semaphore(8)

        async def _check(tid: str) -> InterruptReviewPayload | None:
            async with sem:
                return await self._aextract_interrupt_payload(tid)

        results = await asyncio.gather(*(_check(tid) for tid in thread_ids))
        return [payload for payload in results if payload is not None]

    async def aget_overview(self) -> dict[str, Any]:
        """Returns lightweight dashboard badge counts, active workers, and budget snapshot."""
        pending = await self._acollect_pending_approvals()

        def _sync_summary() -> dict[str, Any]:
            active_all = self.backlog_store.list_active_for_dedup()
            active_workers = [
                t.model_dump(exclude={"embedding"}) for t in active_all if t.status == "IN_PROGRESS"
            ]
            queued_count = sum(1 for t in active_all if t.status in ("QUEUED", "PAUSED_PREEMPTED"))
            active_k = sum(1 for e in self.knowledge_store.entries.values() if e.state == "ACTIVE")
            suspect_k = sum(
                1 for e in self.knowledge_store.entries.values() if e.state == "SUSPECT"
            )
            quarantined_k = len(self.knowledge_store.quarantined)
            metrics = self.telemetry_store.get_dashboard_metrics()
            return {
                "active_workers": active_workers,
                "active_workers_count": len(active_workers),
                "queued_backlog_count": queued_count,
                "knowledge_active_count": active_k,
                "knowledge_review_count": suspect_k + quarantined_k,
                "daily_cost_usd": metrics.daily_cost_usd,
                "total_tokens": metrics.total_tokens,
            }

        summary = await asyncio.to_thread(_sync_summary)
        return {
            "server_version": BATUTA_VERSION,
            "pending_approvals_count": len(pending),
            "worker_pool": {
                "enabled": self.worker_enabled,
                "concurrency": self.worker_concurrency,
            },
            "live_executions": self.trace_tracker.list_live_executions(),
            "recent_activity": self.trace_tracker.list_recent_activity(limit=15),
            **summary,
        }

    async def aread_resource(self, uri: str) -> dict[str, Any]:
        """Async resource reader compatible with async-only checkpointers like AsyncPostgresSaver."""
        if uri == "workflow://interrupts/pending":
            pending = [p.model_dump() for p in await self._acollect_pending_approvals()]
            return {"uri": uri, "pending_interrupts": pending}

        if uri.startswith("workflow://tickets/") and uri.endswith("/audit-bundle"):
            ticket_id = uri.removeprefix("workflow://tickets/").removesuffix("/audit-bundle")
            thread_id = f"batuta-{ticket_id}"
            ticket = await asyncio.to_thread(self.backlog_store.get_ticket, ticket_id)
            values: dict[str, Any] = {}
            try:
                snap = await self.graph.aget_state({"configurable": {"thread_id": thread_id}})
                if snap and getattr(snap, "values", None):
                    values = dict(snap.values)
            except Exception:
                try:
                    snap = await asyncio.to_thread(
                        self.graph.get_state, {"configurable": {"thread_id": thread_id}}
                    )
                    if snap and getattr(snap, "values", None):
                        values = dict(snap.values)
                except Exception:
                    pass
            events = await asyncio.to_thread(self.audit_log.list_events, ticket_id)
            spans = await asyncio.to_thread(self._load_ticket_telemetry_spans, ticket_id)
            disk_art = await asyncio.to_thread(self._load_disk_artifacts, ticket_id)
            return self._build_audit_bundle(
                uri,
                ticket_id,
                ticket,
                values,
                events,
                telemetry_spans=spans,
                disk_artifacts=disk_art,
            )

        return await asyncio.to_thread(self.read_resource, uri)

    def read_resource(self, uri: str) -> dict[str, Any]:
        if uri == "workflow://threads/active":
            active_tickets = [
                t.model_dump(exclude={"embedding"})
                for t in self.backlog_store.list_active_for_dedup()
                if t.status in ("IN_PROGRESS", "PAUSED_PREEMPTED", "ESCALATED_HITL")
            ]
            return {"uri": uri, "threads": active_tickets}

        if uri == "workflow://interrupts/pending":
            pending = [p.model_dump() for p in self._collect_pending_approvals()]
            return {"uri": uri, "pending_interrupts": pending}

        if uri == "workflow://backlog/queue":
            queued = [
                t.model_dump(exclude={"embedding"})
                for t in self.backlog_store.list_active_for_dedup()
                if t.status in ("QUEUED", "PAUSED_PREEMPTED")
            ]
            queued.sort(
                key=lambda t: (
                    0 if t["track"] == "TRACK_A_FEATURE" else 1,
                    -int(t["priority_score"]),
                )
            )
            return {"uri": uri, "queue": queued}

        if uri.startswith("workflow://tickets/") and uri.endswith("/audit-bundle"):
            ticket_id = uri.removeprefix("workflow://tickets/").removesuffix("/audit-bundle")
            thread_id = f"batuta-{ticket_id}"
            ticket = self.backlog_store.get_ticket(ticket_id)
            values: dict[str, Any] = {}
            try:
                snap = self.graph.get_state({"configurable": {"thread_id": thread_id}})
                if snap and getattr(snap, "values", None):
                    values = dict(snap.values)
            except Exception as exc:
                logger.debug("Async checkpointer alist() failed: %s", exc)
            events = self.audit_log.list_events(ticket_id)
            spans = self._load_ticket_telemetry_spans(ticket_id)
            disk_art = self._load_disk_artifacts(ticket_id)
            return self._build_audit_bundle(
                uri,
                ticket_id,
                ticket,
                values,
                events,
                telemetry_spans=spans,
                disk_artifacts=disk_art,
            )

        if uri == "knowledge://store/status":
            active = [
                e.model_dump() for e in self.knowledge_store.entries.values() if e.state == "ACTIVE"
            ]
            suspect = [
                e.model_dump()
                for e in self.knowledge_store.entries.values()
                if e.state == "SUSPECT"
            ]
            quarantined = [e.model_dump() for e in self.knowledge_store.quarantined.values()]
            metrics = self.telemetry_store.get_dashboard_metrics()
            return {
                "uri": uri,
                "counts": {
                    "active": len(active),
                    "suspect": len(suspect),
                    "quarantined": len(quarantined),
                },
                "active": active,
                "suspect": suspect,
                "quarantined": quarantined,
                "estimated_tokens_saved_by_hydration": metrics.estimated_tokens_saved_by_hydration,
            }

        raise ValueError(f"Unknown MCP resource URI: {uri}")

    def _collect_pending_approvals(self) -> list[InterruptReviewPayload]:
        pending: list[InterruptReviewPayload] = []
        for tid in self._all_known_thread_ids():
            payload = self._extract_interrupt_payload(tid)
            if payload is not None:
                pending.append(payload)
        return pending

    async def acall_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Async tool dispatcher supporting async-only checkpointers and non-blocking resumes."""
        if name == "list_pending_approvals":
            return {
                "pending_approvals": [
                    p.model_dump() for p in await self._acollect_pending_approvals()
                ]
            }

        if name == "get_interrupt_context":
            thread_id = str(arguments.get("thread_id") or "")
            modality = self._parse_modality(arguments)
            payload = await self._aextract_interrupt_payload(thread_id)
            if payload is None:
                raise KeyError(f"No pending HITL interrupt found for thread_id={thread_id}")
            return {
                "payload": payload.model_dump(),
                "formatted_summary": format_interrupt_for_modality(payload, modality=modality),
            }

        if name == "submit_human_decision":
            thread_id, decision = self._validate_and_build_decision(arguments)
            if thread_id in self._resuming_threads:
                raise RuntimeError(f"Decision resume already in progress for thread_id={thread_id}")
            self._resuming_threads.add(thread_id)
            try:
                self.register_thread(thread_id)
                ticket_id = thread_id.removeprefix("batuta-")
                ticket = await asyncio.to_thread(self.backlog_store.get_ticket, ticket_id)
                self.record_execution_progress(
                    {
                        "thread_id": thread_id,
                        "ticket_id": ticket_id,
                        "title": ticket.title if ticket else "",
                        "track": ticket.track if ticket else "",
                        "worker_id": f"hitl:{decision.reviewer_identity}",
                        "current_node": f"hitl_{decision.decision.lower()}",
                        "status": f"RESUMING_{decision.decision}",
                        "active": True,
                    }
                )
                cfg = {"configurable": {"thread_id": thread_id}}
                cmd: Command[Any] = Command(resume=decision.model_dump())
                try:
                    if hasattr(self.graph, "astream") and hasattr(self.graph, "aget_state"):
                        async for event in self.graph.astream(cmd, config=cfg):
                            if isinstance(event, dict):
                                for node_name, node_out in event.items():
                                    if node_name == "__interrupt__":
                                        continue
                                    st = (
                                        str(node_out.get("status") or "RUNNING")
                                        if isinstance(node_out, dict)
                                        else "RUNNING"
                                    )
                                    rk = (
                                        node_out.get("current_rank")
                                        if isinstance(node_out, dict)
                                        else None
                                    )
                                    att = (
                                        node_out.get("attempt_number")
                                        if isinstance(node_out, dict)
                                        else None
                                    )
                                    self.record_execution_progress(
                                        {
                                            "thread_id": thread_id,
                                            "ticket_id": ticket_id,
                                            "current_node": str(node_name),
                                            "status": st,
                                            "rank": rk,
                                            "attempt": att,
                                            "active": True,
                                        }
                                    )
                        snapshot = await self.graph.aget_state(cfg)
                        resumed: dict[str, Any] = dict(getattr(snapshot, "values", None) or {})
                        if getattr(snapshot, "next", None):
                            intrs: list[Any] = []
                            for task_info in getattr(snapshot, "tasks", []) or []:
                                intrs.extend(getattr(task_info, "interrupts", []) or [])
                            if intrs:
                                resumed["__interrupt__"] = intrs
                    elif hasattr(self.graph, "ainvoke"):
                        resumed = await self.graph.ainvoke(cmd, config=cfg)
                    else:
                        resumed = await asyncio.to_thread(self.graph.invoke, cmd, cfg)
                except Exception as exc:
                    self.record_execution_progress(
                        {
                            "thread_id": thread_id,
                            "ticket_id": ticket_id,
                            "current_node": "error",
                            "status": "FAILED",
                            "active": False,
                            "detail": str(exc),
                        }
                    )
                    raise
                finalized = await asyncio.to_thread(
                    self._finalize_human_decision, thread_id, resumed
                )
                self.record_execution_progress(
                    {
                        "thread_id": thread_id,
                        "ticket_id": finalized["ticket_id"],
                        "current_node": (
                            "hitl_paused" if finalized.get("re_interrupted") else "completed"
                        ),
                        "status": str(finalized.get("status") or "DONE"),
                        "active": False,
                        "detail": str(
                            finalized.get("pr_url") or finalized.get("trigger_reason") or ""
                        ),
                    }
                )
                return finalized
            finally:
                self._resuming_threads.discard(thread_id)

        return await asyncio.to_thread(self.call_tool, name, arguments)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "list_pending_approvals":
            return {
                "pending_approvals": [p.model_dump() for p in self._collect_pending_approvals()]
            }

        if name == "get_interrupt_context":
            thread_id = str(arguments.get("thread_id") or "")
            modality = self._parse_modality(arguments)
            payload = self._extract_interrupt_payload(thread_id)
            if payload is None:
                raise KeyError(f"No pending HITL interrupt found for thread_id={thread_id}")
            return {
                "payload": payload.model_dump(),
                "formatted_summary": format_interrupt_for_modality(payload, modality=modality),
            }

        if name == "submit_human_decision":
            thread_id, decision = self._validate_and_build_decision(arguments)
            self.register_thread(thread_id)
            resumed: dict[str, Any] = self.graph.invoke(
                Command(resume=decision.model_dump()),
                config={"configurable": {"thread_id": thread_id}},
            )
            return self._finalize_human_decision(thread_id, resumed)

        if name == "inject_priority_feature":
            title = str(arguments.get("title") or "").strip()
            spec = str(arguments.get("spec") or "").strip()
            raw_files = arguments.get("target_files")
            if raw_files is None:
                target_files: list[str] = []
            elif isinstance(raw_files, list):
                target_files = [str(f) for f in raw_files if str(f).strip()]
            else:
                raise ValueError("target_files must be a list of file paths")
            raw_prio = int(arguments.get("priority", 90))
            clamped_prio = max(80, min(raw_prio, 100))
            ticket_id = str(arguments.get("ticket_id") or f"FEAT-{uuid.uuid4().hex[:6].upper()}")
            item = IncomingWorkItem(
                ticket_id=ticket_id,
                source="HUMAN_CLI",
                title=title,
                description=spec,
                repo_url=self.repo_path,
                target_files=target_files,
                labels=["type:feature"],
            )
            ticket, triage_decision = self.scheduler.submit_work_item(item)
            if "priority" in arguments or ticket.priority_score != clamped_prio:
                ticket = self.backlog_store.update_priority(ticket.ticket_id, clamped_prio)
            self.register_thread(ticket.thread_id)
            feat_out = {
                "ticket": ticket.model_dump(exclude={"embedding"}),
                "preempt_active_track_b": triage_decision.preempt_active_track_b,
            }
            self.publish_event("feature_injected", feat_out)
            return feat_out

        if name == "pause_or_preempt_worker":
            thread_id_opt = arguments.get("thread_id")
            self.scheduler.preemption.trigger_track_a_preemption(
                str(thread_id_opt) if thread_id_opt else None
            )
            preempt_out = {
                "preempt_requested": True,
                "thread_id": thread_id_opt,
            }
            self.publish_event("worker_preempted", preempt_out)
            return preempt_out

        if name == "review_knowledge_entry":
            entry_id = str(arguments.get("entry_id") or "")
            action = str(arguments.get("action") or "")
            reviewer = str(arguments.get("reviewer_identity") or "").strip()
            if not reviewer:
                raise ValueError("reviewer_identity is required.")
            if action == "VALIDATE":
                retro_action = self.knowledge_store.transition_entry(entry_id, validated=True)
            elif action == "QUARANTINE":
                if (
                    entry_id in self.knowledge_store.entries
                    and self.knowledge_store.entries[entry_id].state == "ACTIVE"
                ):
                    self.knowledge_store.transition_entry(entry_id, mark_suspect=True)
                retro_action = self.knowledge_store.transition_entry(entry_id, validated=False)
            elif action == "PRUNE":
                retro_action = self.knowledge_store.transition_entry(entry_id, prune_confirmed=True)
            else:
                raise ValueError(f"Unsupported knowledge review action: {action}")

            self.knowledge_store.save()
            audit_rec = self.audit_log.record_decision(
                thread_id=f"knowledge-{entry_id}",
                ticket_id=entry_id,
                hitl_stage="KNOWLEDGE_REVIEW",
                decision=action,
                reviewer_identity=reviewer,
            )
            review_out = {
                "action": retro_action.model_dump(),
                "attestation_sha256": audit_rec.attestation_sha256,
            }
            self.publish_event("knowledge_reviewed", review_out)
            return review_out

        raise ValueError(f"Unknown MCP tool: {name}")
