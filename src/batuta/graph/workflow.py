import hashlib
import os
import shutil
import tempfile
import threading
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from batuta.artifacts import TicketArtifactStore
from batuta.backlog.scheduler import PreemptionCoordinator
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.deliberation.schemas import (
    FileModificationPlan,
    ImplementationSpec,
    TestPlan,
)
from batuta.execution_trace import emit_node_enter, emit_trace_log
from batuta.gateway.model_registry import (
    ModelBindingMetadata,
    ModelRegistry,
    active_telemetry_context,
)
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.circuit_breaker import CircuitBreakerTrippedError, TicketCircuitBreaker
from batuta.governance.notifications import InterruptNotifier
from batuta.governance.policies import GovernancePolicyEngine
from batuta.graph.state import (
    BatutaWorkflowState,
    HumanApprovalDecision,
    InterruptReviewPayload,
    TaskInput,
)
from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
from batuta.knowledge.retrospective import RetrospectiveCurator
from batuta.knowledge.schemas import AnnotationPhase, CandidateInsight
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import DriverKind, SandboxManager
from batuta.telemetry.schemas import SpanRecord
from batuta.telemetry.store import TelemetryStore
from batuta.triage.file_finder import discover_relevant_files
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.diff_validator import DiffSpecValidator
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


@dataclass
class WorkflowDependencies:
    model_registry: ModelRegistry
    knowledge_store: KnowledgeStore
    sandbox_manager: SandboxManager
    coding_harness: HeadlessCodingHarness
    gate_runner: VerificationGateRunner
    pr_publisher: DraftPRPublisher
    proxy: ModelGatewayProxy | None = None
    driver_override: DriverKind | None = None
    persist_knowledge: bool = True
    dry_run_vcs: bool = False
    deliberation_orchestrator: BatutaGroupChatOrchestrator | None = None
    peer_reviewer: PostImplementationPeerReviewer | None = None
    preemption_coordinator: PreemptionCoordinator | None = None
    curator_agent: RetrospectiveCuratorAgent | None = None
    telemetry_store: TelemetryStore | None = None
    circuit_breaker: TicketCircuitBreaker | None = None
    governance_policy: GovernancePolicyEngine | None = None
    audit_log: GovernanceAuditLog | None = None
    notifier: InterruptNotifier | None = None
    artifact_store: TicketArtifactStore | None = None
    on_phase_event: Callable[[dict[str, Any]], Any] | None = None


@dataclass(frozen=True)
class WorkflowOptions:
    """Feature flags configuring optional stages of the Batuta workflow graph."""

    enable_deliberation: bool = True
    enable_peer_review: bool = True
    enable_triage_governance: bool = True
    enable_preemption: bool = True
    enable_curator_agent: bool = True
    enable_telemetry_and_breakers: bool = True
    enable_post_patch_policy: bool = True


def route_after_deliberation(
    state: BatutaWorkflowState,
) -> Literal["provision_sandbox", "hitl_escalation"]:
    """Routes to sandbox provisioning ONLY when unanimous 3-way sign-off holds with no breaking change."""
    delib = state.get("deliberation_result") or {}
    if delib.get("converged") is True and not delib.get("requires_breaking_change_hitl", False):
        return "provision_sandbox"
    return "hitl_escalation"


def route_after_peer_review(
    state: BatutaWorkflowState,
    max_peer_rejections: int = 2,
) -> Literal["publish_draft_pr", "peer_review_rework", "hitl_escalation"]:
    """Routes after post-implementation Security + QA diff review."""
    review = state.get("peer_review_result") or {}
    if review.get("approved") is True:
        return "publish_draft_pr"

    rejections = state.get("peer_review_rejections", 0)
    max_attempts = state["task"].get("max_attempts", 3)
    if rejections >= max_peer_rejections or state["attempt_number"] >= max_attempts:
        return "hitl_escalation"
    return "peer_review_rework"


def route_after_verification(
    state: BatutaWorkflowState,
    max_configured_rank: int = 4,
) -> Literal["publish_draft_pr", "hitl_escalation", "retry_same_rank", "step_up_next_rank"]:
    """Deterministic conditional routing after Verification Gate execution."""
    report = state.get("verification_report") or {}
    if report.get("overall_passed"):
        return "publish_draft_pr"

    gate_results = report.get("gate_results") or []
    gitleaks_failed = any(
        g.get("gate_name") == "GITLEAKS_SECRETS" and not g.get("passed", True) for g in gate_results
    )
    max_attempts = state["task"].get("max_attempts", 3)

    if gitleaks_failed or state["attempt_number"] >= max_attempts:
        return "hitl_escalation"

    if state["attempt_number"] == 1:
        return "retry_same_rank"

    if state["current_rank"] < max_configured_rank:
        return "step_up_next_rank"

    return "hitl_escalation"


def apply_retry_transition(
    state: BatutaWorkflowState,
    step_up: bool,
    max_configured_rank: int = 4,
) -> dict[str, Any]:
    next_attempt = state["attempt_number"] + 1
    next_rank = (
        min(state["current_rank"] + 1, max_configured_rank) if step_up else state["current_rank"]
    )
    report = state.get("verification_report") or {}
    diagnostics = report.get("actionable_fix_diagnostics", [])
    annotations = list(state.get("session_annotations") or [])
    for diag in diagnostics:
        annotations.append({"attempt": state["attempt_number"], "diagnostic": diag})
    return {
        "attempt_number": next_attempt,
        "current_rank": next_rank,
        "failure_diagnostics": diagnostics,
        "session_annotations": annotations,
        "status": "IMPLEMENTING",
    }


@asynccontextmanager
async def create_checkpointer(
    postgres_dsn: str | None = None,
    sqlite_path: str | Path | None = ".batuta/checkpoints.db",
) -> AsyncIterator[Any]:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        try:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
            from psycopg.rows import dict_row
            from psycopg_pool import AsyncConnectionPool
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                'PostgreSQL checkpointer requires the optional extra: pip install "batuta[postgres]"'
            ) from exc

        async with AsyncConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
            open=False,
        ) as pool:
            saver = AsyncPostgresSaver(pool)  # type: ignore[arg-type]
            await saver.setup()
            yield saver
    elif sqlite_path and str(sqlite_path) != ":memory:":
        from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver

        yield SqliteCheckpointSaver(sqlite_path)
    else:
        from langgraph.checkpoint.memory import MemorySaver

        yield MemorySaver()


def _is_resuming_interrupt() -> bool:
    """Returns True when LangGraph re-enters an interrupted node with resume values."""
    try:
        from langgraph.config import get_config

        cfg = get_config()
        scratchpad = (cfg.get("configurable") or {}).get("__pregel_scratchpad")
        return bool(getattr(scratchpad, "resume", None))
    except Exception:
        return False


def _interrupt_dedup_key(state: BatutaWorkflowState, stage: str) -> tuple[str, str, int, int]:
    return (
        state["thread_id"],
        stage,
        state.get("attempt_number", 1),
        len(state.get("attestation_records") or []),
    )


def _truncate_diff_preview(diff_text: str, max_chars: int = 24000) -> str:
    if len(diff_text) <= max_chars:
        return diff_text
    marker = "\n... [DIFF TRUNCATED]"
    return diff_text[: max_chars - len(marker)] + marker


def _build_hitl_review_payload(
    state: BatutaWorkflowState,
    stage: str,
    *,
    gitleaks_failed: bool,
) -> InterruptReviewPayload:
    """Pure builder constructing the structured HITL review payload for any escalation stage."""
    task = state["task"]
    report = state.get("verification_report") or {}
    delib = state.get("deliberation_result") or {}
    spec = state.get("implementation_spec") or {}
    review = state.get("peer_review_result") or {}
    patch_result = state.get("patch_result") or {}
    mod_files = patch_result.get("modified_files") or []

    risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = "HIGH"
    if stage == "CIRCUIT_BREAKER":
        trigger_reason = (
            state.get("circuit_breaker_error")
            or "Ticket circuit breaker tripped (token/cost/wall-time budget exceeded)."
        )
        security_summary = trigger_reason
    elif stage == "POST_PATCH_POLICY":
        triggers = state.get("failure_diagnostics") or []
        trigger_reason = (
            "; ".join(triggers)
            if triggers
            else "High-impact post-patch diff requires explicit human approval."
        )
        security_summary = "Post-patch schema/dependency/security policy gate triggered."
    elif stage == "DEBATE_DEADLOCK":
        trigger_reason = (
            delib.get("deadlock_reason")
            or "Deliberation reached 6-turn limit without unanimous 3-way sign-off."
        )
        security_summary = (state.get("design_audit_verdict") or {}).get(
            "veto_reason"
        ) or "Design consensus not reached."
    elif stage == "BREAKING_CHANGE":
        trigger_reason = (
            "Lead Architect flagged breaking_change=True; explicit human approval required "
            "before sandboxed implementation."
        )
        security_summary = (state.get("design_audit_verdict") or {}).get(
            "standards_compliance_notes"
        ) or "Pre-implementation design approved."
    elif stage == "PEER_REVIEW":
        risk_level = "CRITICAL" if review.get("vetoed") else "HIGH"
        trigger_reason = (
            f"Post-implementation peer review rejected diff "
            f"({state.get('peer_review_rejections', 0)} rejection(s))."
        )
        rems = review.get("actionable_remediation") or []
        security_summary = "; ".join(rems) if rems else "Peer review rejected diff."
    elif gitleaks_failed:
        risk_level = "CRITICAL"
        trigger_reason = (
            "GITLEAKS_SECRETS detected exposed secret in workspace; branch push blocked."
        )
        diags = report.get("actionable_fix_diagnostics") or []
        security_summary = "; ".join(diags) if diags else "Secret leak detected."
    else:
        trigger_reason = (
            f"Verification failed after {state['attempt_number']} attempts "
            f"(rank={state['current_rank']})."
        )
        diags = report.get("actionable_fix_diagnostics") or []
        security_summary = "; ".join(diags) if diags else "No diagnostics."

    arch_summary = spec.get("architectural_summary") or (
        f"Target files: {', '.join(task['target_files'])}"
    )
    return InterruptReviewPayload(
        thread_id=state["thread_id"],
        ticket_id=task["ticket_id"],
        trigger_reason=trigger_reason,
        risk_level=risk_level,
        architectural_summary=arch_summary,
        security_verdict_summary=security_summary,
        diff_stat_summary=f"Modified {len(mod_files)} file(s): {', '.join(mod_files)}",
    )


class WorkflowNodes:
    """Encapsulates all Batuta LangGraph workflow node implementations and per-graph runtime helpers."""

    def __init__(
        self,
        deps: WorkflowDependencies,
        options: WorkflowOptions | None = None,
    ) -> None:
        self.deps = deps
        self.flags = options or WorkflowOptions()
        self.orchestrator = (
            deps.deliberation_orchestrator
            or BatutaGroupChatOrchestrator(
                deps.model_registry, dry_run=deps.sandbox_manager.dry_run
            )
            if self.flags.enable_deliberation
            else None
        )
        self.reviewer = (
            deps.peer_reviewer
            or PostImplementationPeerReviewer(
                deps.model_registry, dry_run=deps.sandbox_manager.dry_run
            )
            if self.flags.enable_peer_review
            else None
        )
        self.curator_agent = (
            deps.curator_agent
            or RetrospectiveCuratorAgent(
                deps.knowledge_store,
                model_registry=deps.model_registry,
                dry_run=deps.sandbox_manager.dry_run,
            )
            if self.flags.enable_curator_agent
            else None
        )
        self.telemetry_store = (
            deps.telemetry_store if self.flags.enable_telemetry_and_breakers else None
        )
        self.circuit_breaker = (
            deps.circuit_breaker if self.flags.enable_telemetry_and_breakers else None
        )
        self.governance_policy = (
            deps.governance_policy or GovernancePolicyEngine()
            if self.flags.enable_post_patch_policy or self.flags.enable_telemetry_and_breakers
            else None
        )
        self.audit_log = deps.audit_log if self.flags.enable_telemetry_and_breakers else None
        self.notifier = deps.notifier if self.flags.enable_telemetry_and_breakers else None

        if self.telemetry_store is not None or self.circuit_breaker is not None:
            deps.model_registry.attach_telemetry(self.telemetry_store, self.circuit_breaker)

        self._state_lock = threading.Lock()
        self._notified_interrupts: set[tuple[str, str, int, int]] = set()
        self._snapshotted_diffs: dict[tuple[str, str, int, int], tuple[str, str]] = {}
        self._cached_full_diffs: OrderedDict[tuple[str, int, int], tuple[str, str, str]] = (
            OrderedDict()
        )

    # ------------------------------------------------------------------
    # Shared node helpers
    # ------------------------------------------------------------------

    def _extract_workspace_diff_cached(self, state: BatutaWorkflowState) -> tuple[str, str, str]:
        ws_path = state.get("workspace_path")
        if not ws_path or not Path(ws_path).exists():
            fallback_diff = state.get("latest_git_diff") or ""
            fallback_sha = state.get("pending_diff_sha256") or (
                hashlib.sha256(fallback_diff.encode("utf-8")).hexdigest() if fallback_diff else ""
            )
            return fallback_diff, fallback_sha, fallback_diff
        cache_key = (
            ws_path,
            state.get("attempt_number", 1),
            len(state.get("attestation_records") or []),
        )
        with self._state_lock:
            cached = self._cached_full_diffs.get(cache_key)
            if cached is not None:
                self._cached_full_diffs.move_to_end(cache_key)
                return cached
        full_diff = DiffSpecValidator.extract_workspace_diff(ws_path, max_chars=None)
        if full_diff:
            diff_sha = hashlib.sha256(full_diff.encode("utf-8")).hexdigest()
            preview = _truncate_diff_preview(full_diff)
            result = (full_diff, diff_sha, preview)
            with self._state_lock:
                self._cached_full_diffs[cache_key] = result
                self._cached_full_diffs.move_to_end(cache_key)
                while len(self._cached_full_diffs) > 32:
                    self._cached_full_diffs.popitem(last=False)
            return result
        fallback_diff = state.get("latest_git_diff") or ""
        fallback_sha = state.get("pending_diff_sha256") or ""
        return fallback_diff, fallback_sha, fallback_diff

    def _snapshot_workspace_diff(self, state: BatutaWorkflowState) -> tuple[str | None, str | None]:
        full_diff, diff_sha, preview = self._extract_workspace_diff_cached(state)
        if full_diff or diff_sha:
            return diff_sha or None, preview or None
        return state.get("pending_diff_sha256"), state.get("latest_git_diff")

    def _sandbox_is_active(self, state: BatutaWorkflowState) -> bool:
        sandbox_id = state.get("sandbox_id")
        ws_path = state.get("workspace_path")
        return bool(
            sandbox_id is not None
            and sandbox_id in self.deps.sandbox_manager._active_sessions
            and ws_path
            and Path(ws_path).exists()
        )

    def _cleanup_workspace_if_deferred(self, state: BatutaWorkflowState) -> None:
        sandbox_id = state.get("sandbox_id")
        if sandbox_id and sandbox_id in self.deps.sandbox_manager._active_sessions:
            self.deps.sandbox_manager.destroy(sandbox_id, cleanup_workspace=True)
            return
        ws_path = state.get("workspace_path")
        if ws_path and state.get("workspace_ephemeral") is True:
            shutil.rmtree(ws_path, ignore_errors=True)

    def _emit_phase_event(
        self,
        state: BatutaWorkflowState,
        *,
        current_node: str,
        status: str,
        detail: str = "",
    ) -> None:
        cb = self.deps.on_phase_event
        if cb is None:
            return
        task = state["task"]
        try:
            cb(
                {
                    "thread_id": state["thread_id"],
                    "ticket_id": task["ticket_id"],
                    "title": task.get("title", ""),
                    "track": state.get("track", ""),
                    "current_node": current_node,
                    "status": status,
                    "rank": state.get("current_rank"),
                    "attempt": state.get("attempt_number"),
                    "active": True,
                    "detail": detail,
                }
            )
        except Exception:
            pass

    def _record_artifact_json(self, ticket_id: str, filename: str, payload: Any) -> None:
        if self.deps.artifact_store is None:
            return
        try:
            self.deps.artifact_store.record_json(ticket_id, filename, payload)
        except Exception:
            pass

    def _record_artifact_diff(self, ticket_id: str, diff_text: str | None) -> None:
        if self.deps.artifact_store is None or not diff_text:
            return
        try:
            self.deps.artifact_store.record_diff(ticket_id, diff_text)
        except Exception:
            pass

    def _record_artifact_error(
        self, ticket_id: str, phase: str, exc: Exception, attempt: int | None = None
    ) -> None:
        if self.deps.artifact_store is None:
            return
        try:
            self.deps.artifact_store.record_error(
                ticket_id, phase=phase, error_message=str(exc), attempt=attempt
            )
        except Exception:
            pass

    def _tel_ctx(self, state: BatutaWorkflowState, phase: str) -> Any:
        if not self.flags.enable_telemetry_and_breakers:
            return nullcontext()
        return active_telemetry_context(
            ticket_id=state["task"]["ticket_id"],
            thread_id=state["thread_id"],
            phase=phase,
        )

    def _record_node_span(
        self,
        state: BatutaWorkflowState,
        *,
        phase: str,
        agent_role: str,
        status: Literal["OK", "ERROR", "CIRCUIT_TRIPPED", "HITL_PAUSED"] = "OK",
        error_message: str | None = None,
    ) -> None:
        if self.telemetry_store is None:
            return
        now = datetime.now(UTC).isoformat()
        self.telemetry_store.record_span(
            SpanRecord(
                trace_id=uuid.uuid4().hex,
                span_id=uuid.uuid4().hex[:16],
                ticket_id=state["task"]["ticket_id"],
                thread_id=state["thread_id"],
                agent_role=agent_role,
                phase=phase,
                resolved_rank=state.get("current_rank"),
                status=status,
                error_message=error_message,
                started_at=now,
                ended_at=now,
            )
        )

    def _append_insight_annotations(
        self,
        state: BatutaWorkflowState,
        phase: AnnotationPhase,
        insights: Sequence[CandidateInsight],
    ) -> list[dict[str, Any]]:
        annotations = list(state.get("session_annotations") or [])
        for insight in insights:
            annotations.append(
                self.deps.knowledge_store.record_annotation(
                    phase=phase,
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )
        return annotations

    def _record_audit_attestation(
        self,
        state: BatutaWorkflowState,
        stage: str,
        decision: HumanApprovalDecision,
        *,
        diff_sha256: str = "",
    ) -> list[dict[str, Any]]:
        attestations = list(state.get("attestation_records") or [])
        if self.audit_log is not None:
            rec = self.audit_log.record_decision(
                thread_id=state["thread_id"],
                ticket_id=state["task"]["ticket_id"],
                hitl_stage=stage,
                decision=decision.decision,
                reviewer_identity=decision.reviewer_identity,
                revision_instructions=decision.revision_instructions,
                diff_sha256=diff_sha256,
            )
            attestations.append(rec.model_dump())
        return attestations

    def _notify_interrupt_once(
        self,
        state: BatutaWorkflowState,
        stage: str,
        payload: InterruptReviewPayload,
        *,
        is_resuming: bool,
        span_phase: str,
        span_role: str,
    ) -> tuple[str, str, int, int]:
        dedup_key = _interrupt_dedup_key(state, stage)
        if not is_resuming and dedup_key not in self._notified_interrupts:
            self._notified_interrupts.add(dedup_key)
            if self.notifier is not None:
                self.notifier.notify_interrupt(payload.model_dump())
            self._record_node_span(
                state, phase=span_phase, agent_role=span_role, status="HITL_PAUSED"
            )
        return dedup_key

    def _trip_breaker(
        self, state: BatutaWorkflowState, exc: CircuitBreakerTrippedError, phase: str
    ) -> Command[Literal["hitl_escalation"]]:
        diff_sha, preview_diff = self._snapshot_workspace_diff(state)
        if state.get("sandbox_id"):
            self.deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]
        self._record_node_span(
            state,
            phase=phase,
            agent_role="circuit_breaker",
            status="CIRCUIT_TRIPPED",
            error_message=str(exc),
        )
        return Command(
            goto="hitl_escalation",
            update={
                "sandbox_id": None,
                "workspace_path": None,
                "workspace_ephemeral": False,
                "pending_diff_sha256": diff_sha,
                "latest_git_diff": preview_diff,
                "status": "CIRCUIT_BREAKER_TRIPPED",
                "hitl_stage": "CIRCUIT_BREAKER",
                "circuit_breaker_error": str(exc),
            },
        )

    def _provision_fresh_sandbox(self, state: BatutaWorkflowState) -> tuple[str, str, bool]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        branch_name = state["branch_name"]
        if self.deps.sandbox_manager.dry_run:
            ws_path = tempfile.mkdtemp(prefix=f"batuta-dryrun-{ticket_id}-")
            ephemeral = True
        else:
            ws_path = self.deps.sandbox_manager.prepare_workspace(
                repo_url=task["repo_url"],
                base_branch=task.get("base_branch", "main"),
                branch_name=branch_name,
                ticket_id=ticket_id,
            )
            ephemeral = True

        socket_dir = (
            str(self.deps.proxy.socket_dir)
            if self.deps.proxy and self.deps.proxy.socket_dir
            else None
        )
        session = self.deps.sandbox_manager.provision(
            ticket_id=ticket_id,
            workspace_path=ws_path,
            branch_name=branch_name,
            driver=self.deps.driver_override,
            proxy_socket_dir=socket_dir,
            ephemeral_workspace=ephemeral,
        )

        # Persistent detached container reuse (1 warm boot per ticket instead of 21 cold boots)
        docker_cfg = (self.deps.sandbox_manager.config.get("drivers") or {}).get("docker") or {}
        reuse_enabled = bool(docker_cfg.get("reuse_container", True))
        if not self.deps.sandbox_manager.dry_run and session.driver == "docker" and reuse_enabled:
            start_res = self.deps.sandbox_manager.start_container(session.sandbox_id)
            if start_res.exit_code != 0:
                session.container_running = False

        return session.sandbox_id, session.workspace_path, session.ephemeral_workspace

    def _check_preemption(self, state: BatutaWorkflowState, paused_before_node: str) -> bool:
        if (
            self.flags.enable_preemption
            and state.get("track") == "TRACK_B_BUG"
            and self.deps.preemption_coordinator is not None
            and self.deps.preemption_coordinator.should_preempt_track_b()
        ):
            if state.get("sandbox_id"):
                self.deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]
            interrupt(
                {
                    "reason": "PREEMPTED_BY_TRACK_A",
                    "thread_id": state["thread_id"],
                    "ticket_id": state["task"]["ticket_id"],
                    "paused_before_node": paused_before_node,
                }
            )
            return True
        return False

    def _build_fallback_spec_and_plan(
        self, state: BatutaWorkflowState
    ) -> tuple[ImplementationSpec, TestPlan]:
        task = state["task"]
        spec_dict = state.get("implementation_spec")
        tp_dict = state.get("test_plan")
        if spec_dict is not None and tp_dict is not None:
            return ImplementationSpec(**spec_dict), TestPlan(**tp_dict)

        patch_routing = (state.get("patch_result") or {}).get("model_routing")
        if patch_routing:
            fallback_routing = ModelBindingMetadata(**patch_routing)
        else:
            cand = self.deps.model_registry.get_candidates(state["current_rank"])[0]
            fallback_routing = ModelBindingMetadata(
                requested_rank=state["current_rank"],
                resolved_rank=state["current_rank"],
                max_configured_rank=self.deps.model_registry.max_rank,
                resolved_provider=cand.provider,
                resolved_model=cand.model,
            )

        spec = (
            ImplementationSpec(**spec_dict)
            if spec_dict is not None
            else ImplementationSpec(
                model_routing=fallback_routing,
                spec_id=f"fastpath-spec-{task['ticket_id']}",
                ticket_id=task["ticket_id"],
                architectural_summary=task["title"],
                file_plans=[
                    FileModificationPlan(
                        file_path=fp,
                        action="MODIFY",
                        responsibilities=task["description"],
                    )
                    for fp in (task.get("target_files") or [])
                ],
                step_by_step_instructions=[task["description"]],
                modularity_and_complexity_notes="Deliberation disabled; reviewing direct patch.",
                consensus_status="FINALIZED",
            )
        )
        test_plan = (
            TestPlan(**tp_dict)
            if tp_dict is not None
            else TestPlan(
                model_routing=fallback_routing,
                plan_id=f"fastpath-plan-{task['ticket_id']}",
                ticket_id=task["ticket_id"],
                acceptance_criteria=[task["description"]],
                test_cases=[],
                required_commands=list(task.get("test_commands") or ["pytest -q"]),
                minimum_coverage_expectations="All targeted verification gates pass.",
                qa_sign_off="APPROVED",
            )
        )
        return spec, test_plan

    def _route_hitl_decision(
        self,
        state: BatutaWorkflowState,
        stage: str,
        decision: HumanApprovalDecision,
        *,
        gitleaks_failed: bool,
        base_update: dict[str, Any],
    ) -> Command[Any]:
        task = state["task"]
        if decision.decision == "ABORT":
            self._cleanup_workspace_if_deferred(state)
            return Command(
                goto="run_retrospective",
                update={
                    **base_update,
                    "workspace_path": None,
                    "workspace_ephemeral": False,
                    "status": "FAILED",
                },
            )

        if (
            self.flags.enable_deliberation
            and stage == "BREAKING_CHANGE"
            and decision.decision == "APPROVE"
        ):
            return Command(
                goto="provision_sandbox",
                update={**base_update, "hitl_stage": None, "status": "SPEC_APPROVED"},
            )

        if (
            self.flags.enable_post_patch_policy
            and stage == "POST_PATCH_POLICY"
            and decision.decision == "APPROVE"
        ):
            return Command(
                goto="publish_draft_pr",
                update={
                    **base_update,
                    "policy_gate_approved": True,
                    "hitl_stage": None,
                    "status": "PEER_APPROVED",
                },
            )

        if (
            self.flags.enable_deliberation
            and stage in ("DEBATE_DEADLOCK", "BREAKING_CHANGE")
            and decision.decision == "REVISE"
        ):
            return Command(
                goto="run_deliberation",
                update={
                    **base_update,
                    "human_debate_guidance": decision.revision_instructions,
                    "hitl_stage": None,
                    "status": "DEBATING",
                },
            )

        if (
            stage in ("VERIFICATION", "PEER_REVIEW", "POST_PATCH_POLICY", "CIRCUIT_BREAKER")
            and decision.decision == "REVISE"
            and not gitleaks_failed
        ):
            self._cleanup_workspace_if_deferred(state)
            if self.circuit_breaker is not None:
                if stage == "CIRCUIT_BREAKER":
                    self.circuit_breaker.reset_ticket_budget_window(task["ticket_id"])
                else:
                    self.circuit_breaker.start_ticket_timer(task["ticket_id"], reset=True)
            new_diags = list(state.get("failure_diagnostics") or [])
            if decision.revision_instructions:
                new_diags.append(f"[HITL_REVISION]: {decision.revision_instructions}")
            rev_update: dict[str, Any] = {
                **base_update,
                "workspace_path": None,
                "workspace_ephemeral": False,
                "failure_diagnostics": new_diags,
                "attempt_number": 1,
                "escalated_from_rank": None,
                "peer_review_rejections": 0,
                "hitl_stage": None,
                "status": "IMPLEMENTING",
            }
            if self.flags.enable_post_patch_policy:
                rev_update["policy_gate_approved"] = False
            if self.flags.enable_telemetry_and_breakers:
                rev_update["circuit_breaker_error"] = None
            if (
                stage == "CIRCUIT_BREAKER"
                and self.flags.enable_deliberation
                and not state.get("implementation_spec")
            ):
                rev_update["human_debate_guidance"] = decision.revision_instructions
                rev_update["status"] = "DEBATING"
                return Command(goto="run_deliberation", update=rev_update)
            return Command(goto="provision_sandbox", update=rev_update)

        self._cleanup_workspace_if_deferred(state)
        return Command(
            goto="run_retrospective",
            update={
                **base_update,
                "workspace_path": None,
                "workspace_ephemeral": False,
                "status": "ESCALATED_HITL",
            },
        )

    # ------------------------------------------------------------------
    # Graph nodes
    # ------------------------------------------------------------------

    def ingest_task(self, state: BatutaWorkflowState) -> dict[str, Any]:
        task_obj = TaskInput(**state["task"])
        if not task_obj.target_files and Path(task_obj.repo_url).exists():
            task_obj.target_files = discover_relevant_files(
                task_obj.repo_url,
                f"{task_obj.title}\n{task_obj.description}",
                embedder=self.deps.model_registry.build_embedder(),
            )
        if self.circuit_breaker is not None:
            self.circuit_breaker.start_ticket_timer(task_obj.ticket_id)

        out: dict[str, Any] = {
            "task": task_obj.model_dump(),
            "thread_id": state.get("thread_id") or f"batuta-{task_obj.ticket_id}",
            "branch_name": state.get("branch_name") or f"batuta/{task_obj.ticket_id}",
            "current_rank": task_obj.initial_rank,
            "attempt_number": 1,
            "failure_diagnostics": [],
            "session_annotations": list(state.get("session_annotations") or []),
            "escalated_from_rank": None,
            "status": "INGESTED",
        }
        if self.flags.enable_deliberation:
            out["peer_review_rejections"] = 0
            out["hitl_stage"] = None
        if self.flags.enable_triage_governance:
            pre_triggers = (
                self.governance_policy.evaluate_pre_flight_targets(task_obj.target_files)
                if self.governance_policy is not None
                else []
            )
            requires_triage = bool(state.get("requires_triage_hitl") or pre_triggers)
            out["preempted_at_node"] = None
            out["requires_triage_hitl"] = requires_triage
            out["triage_approved"] = bool(state.get("triage_approved", not requires_triage))
        if self.flags.enable_telemetry_and_breakers:
            out["policy_gate_approved"] = bool(state.get("policy_gate_approved", False))
            out["circuit_breaker_error"] = None
            out["attestation_records"] = list(state.get("attestation_records") or [])
        self._record_artifact_json(task_obj.ticket_id, "00_task.json", out["task"])
        return out

    def hydrate_context(self, state: BatutaWorkflowState) -> dict[str, Any]:
        emit_node_enter(
            "hydrate_context",
            status="HYDRATING",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
        )
        task = state["task"]
        target_files = task["target_files"]
        repo_url = task["repo_url"]

        blob_shas: dict[str, str] = {}
        ast_hashes: dict[str, str] = {}
        if Path(repo_url).exists():
            blob_shas = self.deps.knowledge_store.compute_git_blob_shas(repo_url, target_files)
            ast_hashes = self.deps.knowledge_store.compute_ast_symbol_hashes(repo_url, target_files)

        hydrated = self.deps.knowledge_store.hydrate_for_files(
            target_files,
            current_blob_shas=blob_shas or None,
            current_ast_hashes=ast_hashes or None,
        )
        quirks = self.deps.knowledge_store.load_quirks_markdown()

        if self.telemetry_store is not None and hydrated["active"]:
            self.telemetry_store.record_hydration_savings(
                ticket_id=task["ticket_id"],
                thread_id=state["thread_id"],
                active_entries_count=len(hydrated["active"]),
            )

        annotations = list(state.get("session_annotations") or [])
        suspect_ids = [e.entry_id for e in hydrated["suspect"]]
        if suspect_ids:
            annotations.append(
                self.deps.knowledge_store.record_annotation(
                    phase="HYDRATE",
                    attempt=state["attempt_number"],
                    message=(
                        f"Flagged SUSPECT knowledge entries on hydration: {', '.join(suspect_ids)}"
                    ),
                    target_files=target_files,
                    suspect_entry_ids=suspect_ids,
                )
            )

        exact_ids = {e.entry_id for e in hydrated["active"]} | {
            e.entry_id for e in hydrated["suspect"]
        }
        semantic_query = f"{task['title']}\n{task['description']}\n{' '.join(target_files)}"
        semantic_lessons = self.deps.knowledge_store.retrieve_semantic_entries(
            semantic_query,
            exclude_ids=exact_ids,
            top_k=3,
            embedder=self.deps.model_registry.build_embedder(),
        )

        hydrated_payload = {
            "active": [e.model_dump() for e in hydrated["active"]],
            "suspect": [e.model_dump() for e in hydrated["suspect"]],
            "semantic_lessons": [e.model_dump() for e in semantic_lessons],
            "quirks_markdown": quirks,
        }
        self._record_artifact_json(task["ticket_id"], "01_hydrated_context.json", hydrated_payload)
        return {
            "hydrated_context": hydrated_payload,
            "session_annotations": annotations,
            "status": "CONTEXT_HYDRATED",
        }

    def triage_governance_gate(self, state: BatutaWorkflowState) -> Command[Any]:
        emit_node_enter(
            "triage_governance_gate",
            status="TRIAGING",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
        )
        next_after_triage: Literal["run_deliberation", "provision_sandbox"] = (
            "run_deliberation" if self.flags.enable_deliberation else "provision_sandbox"
        )
        if state.get("requires_triage_hitl") is not True or state.get("triage_approved"):
            return Command(goto=next_after_triage)

        task = state["task"]
        triggers = (
            self.governance_policy.evaluate_pre_flight_targets(task["target_files"])
            if self.governance_policy is not None
            else []
        )
        reason = (
            "; ".join(triggers)
            if triggers
            else "Sensitive module touched (auth/schema/CI); governance approval required."
        )
        payload = InterruptReviewPayload(
            thread_id=state["thread_id"],
            ticket_id=task["ticket_id"],
            trigger_reason=reason,
            risk_level="HIGH",
            architectural_summary=f"Target files: {', '.join(task['target_files'])}",
            security_verdict_summary="Pre-deliberation high-impact governance policy gate.",
            diff_stat_summary="No changes applied yet.",
        )
        dedup_key = self._notify_interrupt_once(
            state,
            "TRIAGE_GOVERNANCE",
            payload,
            is_resuming=_is_resuming_interrupt(),
            span_phase="TRIAGE",
            span_role="governance_gate",
        )

        raw_decision = interrupt(payload.model_dump())
        self._notified_interrupts.discard(dedup_key)
        decision = HumanApprovalDecision(**raw_decision)
        attestations = self._record_audit_attestation(state, "TRIAGE_GOVERNANCE", decision)

        if decision.decision == "ABORT":
            update: dict[str, Any] = {
                "hitl_decision": decision.model_dump(),
                "hitl_stage": "TRIAGE_GOVERNANCE",
                "status": "FAILED",
            }
            if self.flags.enable_telemetry_and_breakers:
                update["attestation_records"] = attestations
            return Command(goto="run_retrospective", update=update)

        update = {
            "hitl_decision": decision.model_dump(),
            "triage_approved": True,
            "hitl_stage": None,
        }
        if decision.revision_instructions:
            update["human_debate_guidance"] = decision.revision_instructions
            if not self.flags.enable_deliberation or decision.decision == "REVISE":
                diags = list(state.get("failure_diagnostics") or [])
                diags.append(f"[TRIAGE_GUIDANCE]: {decision.revision_instructions}")
                update["failure_diagnostics"] = diags
        if self.flags.enable_telemetry_and_breakers:
            update["attestation_records"] = attestations
        return Command(goto=next_after_triage, update=update)

    def run_deliberation(
        self, state: BatutaWorkflowState
    ) -> Command[Literal["provision_sandbox", "hitl_escalation"]]:
        assert self.orchestrator is not None
        emit_node_enter(
            "run_deliberation",
            status="DEBATING",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
        )
        self._check_preemption(state, "run_deliberation")
        task = state["task"]
        ticket_id = task["ticket_id"]
        self._emit_phase_event(
            state,
            current_node="run_deliberation",
            status="DEBATING",
            detail="Running Lead Architect / QA / Security deliberation",
        )

        def _on_turn(turn_record: Any) -> None:
            if self.deps.artifact_store is not None:
                try:
                    self.deps.artifact_store.record_deliberation_turn(
                        ticket_id,
                        turn_number=turn_record.turn_number,
                        speaker=turn_record.speaker,
                        payload=turn_record.model_dump(),
                    )
                except Exception:
                    pass
            self._emit_phase_event(
                state,
                current_node="run_deliberation",
                status="DEBATING",
                detail=(
                    f"Turn {turn_record.turn_number} ({turn_record.speaker}): "
                    f"{str(turn_record.summary)[:140]}"
                ),
            )

        try:
            if self.circuit_breaker is not None:
                self.circuit_breaker.check_before_step(ticket_id)
            with self._tel_ctx(state, "DEBATE"):
                repo_path = task["repo_url"] if Path(task["repo_url"]).exists() else None
                result = self.orchestrator.run_debate(
                    ticket_id=ticket_id,
                    title=task["title"],
                    description=task["description"],
                    target_files=task["target_files"],
                    repo_path=repo_path,
                    hydrated_context=state.get("hydrated_context"),
                    human_revision_notes=state.get("human_debate_guidance"),
                    on_turn_complete=_on_turn,
                )
        except CircuitBreakerTrippedError as exc:
            self._record_artifact_error(
                ticket_id, "run_deliberation", exc, state.get("attempt_number")
            )
            return self._trip_breaker(state, exc, "DEBATE")  # type: ignore[return-value]
        except Exception as exc:
            self._record_artifact_error(
                ticket_id, "run_deliberation", exc, state.get("attempt_number")
            )
            raise

        self._record_node_span(
            state,
            phase="DEBATE",
            agent_role="deliberation_group_chat",
            status="OK" if result.converged else "HITL_PAUSED",
        )
        annotations = self._append_insight_annotations(state, "DEBATE", result.discovered_insights)

        next_rank = state["current_rank"]
        if result.implementation_spec is not None:
            next_rank = min(
                max(state["current_rank"], result.implementation_spec.implementer_min_rank),
                self.deps.model_registry.max_rank,
            )

        hitl_stage: Literal["DEBATE_DEADLOCK", "BREAKING_CHANGE"] | None = None
        if not result.converged:
            hitl_stage = "DEBATE_DEADLOCK"
        elif result.requires_breaking_change_hitl:
            hitl_stage = "BREAKING_CHANGE"

        delib_dict = result.model_dump()
        spec_dict = result.implementation_spec.model_dump() if result.implementation_spec else None
        tp_dict = result.test_plan.model_dump() if result.test_plan else None
        audit_dict = result.audit_verdict.model_dump() if result.audit_verdict else None

        self._record_artifact_json(ticket_id, "02_deliberation.json", delib_dict)
        if spec_dict is not None:
            self._record_artifact_json(ticket_id, "02_implementation_spec.json", spec_dict)
        if tp_dict is not None:
            self._record_artifact_json(ticket_id, "02_test_plan.json", tp_dict)
        if audit_dict is not None:
            self._record_artifact_json(ticket_id, "02_design_audit.json", audit_dict)

        next_target = route_after_deliberation({**state, "deliberation_result": delib_dict})
        return Command(
            goto=next_target,
            update={
                "deliberation_result": delib_dict,
                "implementation_spec": spec_dict,
                "test_plan": tp_dict,
                "design_audit_verdict": audit_dict,
                "current_rank": next_rank,
                "hitl_stage": hitl_stage,
                "session_annotations": annotations,
                "status": "SPEC_APPROVED" if next_target == "provision_sandbox" else "DEBATING",
            },
        )

    def provision_sandbox(self, state: BatutaWorkflowState) -> dict[str, Any]:
        emit_node_enter(
            "provision_sandbox",
            status="PROVISIONING",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
        )
        self._check_preemption(state, "provision_sandbox")
        sandbox_id, ws_path, ws_ephemeral = self._provision_fresh_sandbox(state)
        emit_trace_log(
            "provision_sandbox",
            f"Sandbox {sandbox_id} ready (branch={state.get('branch_name')})",
            category="lifecycle",
        )
        return {
            "sandbox_id": sandbox_id,
            "workspace_path": ws_path,
            "workspace_ephemeral": ws_ephemeral,
            "status": "SANDBOX_READY",
        }

    def run_implementer(self, state: BatutaWorkflowState) -> Command[Any]:
        emit_node_enter(
            "run_implementer",
            status="IMPLEMENTING",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
            workspace_path=state.get("workspace_path"),
        )
        was_preempted = self._check_preemption(state, "run_implementer")
        task = state["task"]
        sandbox_id = state.get("sandbox_id")
        ws_path = state.get("workspace_path")
        ws_ephemeral = bool(state.get("workspace_ephemeral", False))
        if was_preempted or not self._sandbox_is_active(state):
            sandbox_id, ws_path, ws_ephemeral = self._provision_fresh_sandbox(state)
        assert sandbox_id is not None

        should_cancel_fn = (
            self.deps.preemption_coordinator.should_preempt_track_b
            if (
                self.flags.enable_preemption
                and state.get("track") == "TRACK_B_BUG"
                and self.deps.preemption_coordinator is not None
            )
            else None
        )

        self._emit_phase_event(
            state,
            current_node="run_implementer",
            status="IMPLEMENTING",
            detail=f"Attempt {state['attempt_number']} (Rank {state['current_rank']})",
        )
        try:
            if self.circuit_breaker is not None:
                self.circuit_breaker.check_before_step(task["ticket_id"])
            with self._tel_ctx(state, "IMPLEMENT"):
                patch_result = self.deps.coding_harness.execute_patch(
                    ticket_id=task["ticket_id"],
                    title=task["title"],
                    description=task["description"],
                    target_files=task["target_files"],
                    current_rank=state["current_rank"],
                    attempt_number=state["attempt_number"],
                    sandbox_manager=self.deps.sandbox_manager,
                    session_id=sandbox_id,
                    model_registry=self.deps.model_registry,
                    proxy=self.deps.proxy,
                    hydrated_context=state.get("hydrated_context"),
                    failure_diagnostics=state.get("failure_diagnostics") or None,
                    escalated_from_rank=state.get("escalated_from_rank"),
                    implementation_spec=state.get("implementation_spec"),
                    test_plan=state.get("test_plan"),
                    thread_id=state["thread_id"],
                    should_cancel=should_cancel_fn,
                )
        except CircuitBreakerTrippedError as exc:
            self._record_artifact_error(
                task["ticket_id"], "run_implementer", exc, state.get("attempt_number")
            )
            return self._trip_breaker(
                {
                    **state,
                    "sandbox_id": sandbox_id,
                    "workspace_path": ws_path,
                    "workspace_ephemeral": ws_ephemeral,
                },
                exc,
                "IMPLEMENT",
            )
        except Exception as exc:
            self._record_artifact_error(
                task["ticket_id"], "run_implementer", exc, state.get("attempt_number")
            )
            raise

        patch_dict = patch_result.model_dump()
        self._record_artifact_json(task["ticket_id"], "03_patch_result.json", patch_dict)
        diff_sha, preview_diff = self._snapshot_workspace_diff(
            {
                **state,
                "sandbox_id": sandbox_id,
                "workspace_path": ws_path,
                "workspace_ephemeral": ws_ephemeral,
            }
        )
        self._record_artifact_diff(task["ticket_id"], preview_diff)

        annotations = self._append_insight_annotations(
            state, "IMPLEMENT", patch_result.discovered_insights
        )
        _, diff_sha, preview_diff = self._extract_workspace_diff_cached(
            {**state, "workspace_path": ws_path}
        )
        if preview_diff:
            emit_trace_log(
                "run_implementer",
                f"Captured workspace diff ({len(preview_diff)} chars, sha256:{diff_sha[:10]})",
                category="diff",
            )
        return Command(
            goto="run_verification",
            update={
                "sandbox_id": sandbox_id,
                "workspace_path": ws_path,
                "workspace_ephemeral": ws_ephemeral,
                "patch_result": patch_dict,
                "pending_diff_sha256": diff_sha,
                "latest_git_diff": preview_diff,
                "session_annotations": annotations,
                "status": "IMPLEMENTING",
            },
        )

    def run_verification(self, state: BatutaWorkflowState) -> Command[Any]:
        emit_node_enter(
            "run_verification",
            status="VERIFYING",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
            workspace_path=state.get("workspace_path"),
        )
        task = state["task"]
        if not self._sandbox_is_active(state):
            return Command(goto="provision_sandbox", update={"sandbox_id": None})
        sandbox_id = state["sandbox_id"]
        assert sandbox_id is not None

        self._emit_phase_event(
            state,
            current_node="run_verification",
            status="VERIFYING",
            detail=f"Running verification gates (attempt {state['attempt_number']})",
        )
        try:
            if self.circuit_breaker is not None:
                self.circuit_breaker.check_before_step(task["ticket_id"])
            with self._tel_ctx(state, "VERIFY"):
                run_kwargs: dict[str, Any] = {
                    "ticket_id": task["ticket_id"],
                    "attempt_number": state["attempt_number"],
                    "current_rank": state["current_rank"],
                    "task": task,
                    "sandbox_manager": self.deps.sandbox_manager,
                    "session_id": sandbox_id,
                    "model_registry": self.deps.model_registry,
                }
                if self.flags.enable_deliberation:
                    run_kwargs["test_plan"] = state.get("test_plan")
                report = self.deps.gate_runner.run_in_sandbox(**run_kwargs)
        except CircuitBreakerTrippedError as exc:
            self._record_artifact_error(
                task["ticket_id"], "run_verification", exc, state.get("attempt_number")
            )
            return self._trip_breaker(state, exc, "VERIFY")

        self._record_node_span(
            state,
            phase="VERIFY",
            agent_role="verification_runner",
            status="OK" if report.overall_passed else "ERROR",
        )

        report_dict = report.model_dump()
        self._record_artifact_json(task["ticket_id"], "04_verification_report.json", report_dict)
        route = route_after_verification(
            {**state, "verification_report": report_dict},
            max_configured_rank=self.deps.model_registry.max_rank,
        )
        next_target: Literal[
            "publish_draft_pr",
            "run_peer_review",
            "post_patch_policy_gate",
            "retry_same_rank",
            "step_up_next_rank",
            "hitl_escalation",
        ]
        if route == "publish_draft_pr":
            if self.flags.enable_peer_review:
                next_target = "run_peer_review"
            elif self.flags.enable_post_patch_policy:
                next_target = "post_patch_policy_gate"
            else:
                next_target = "publish_draft_pr"
        else:
            next_target = route
        hitl_stage = "VERIFICATION" if next_target == "hitl_escalation" else None
        ver_update: dict[str, Any] = {
            "verification_report": report_dict,
            "hitl_stage": hitl_stage,
            "status": "VERIFYING",
        }
        if next_target == "hitl_escalation":
            diff_sha, preview_diff = self._snapshot_workspace_diff(state)
            ver_update["pending_diff_sha256"] = diff_sha
            ver_update["latest_git_diff"] = preview_diff
        return Command(goto=next_target, update=ver_update)

    def retry_same_rank(self, state: BatutaWorkflowState) -> dict[str, Any]:
        update = apply_retry_transition(
            state, step_up=False, max_configured_rank=self.deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = None
        return update

    def step_up_next_rank(self, state: BatutaWorkflowState) -> dict[str, Any]:
        prev_rank = state["current_rank"]
        update = apply_retry_transition(
            state, step_up=True, max_configured_rank=self.deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = prev_rank
        return update

    def run_peer_review(self, state: BatutaWorkflowState) -> Command[Any]:
        assert self.reviewer is not None
        emit_node_enter(
            "run_peer_review",
            status="CODE_REVIEW",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
            workspace_path=state.get("workspace_path"),
        )
        was_preempted = self._check_preemption(state, "run_peer_review")
        if was_preempted or not self._sandbox_is_active(state):
            return Command(
                goto="provision_sandbox",
                update={
                    "sandbox_id": None,
                    "workspace_path": None,
                    "workspace_ephemeral": False,
                    "status": "SPEC_APPROVED",
                },
            )
        ws_path = state["workspace_path"]
        assert ws_path is not None

        task = state["task"]
        spec, test_plan = self._build_fallback_spec_and_plan(state)
        self._emit_phase_event(
            state,
            current_node="run_peer_review",
            status="CODE_REVIEW",
            detail="Running Security & QA post-implementation diff review",
        )
        try:
            if self.circuit_breaker is not None:
                self.circuit_breaker.check_before_step(task["ticket_id"])
            with self._tel_ctx(state, "CODE_REVIEW"):
                review = self.reviewer.review_patch(
                    ticket_id=task["ticket_id"],
                    workspace_path=ws_path,
                    spec=spec,
                    test_plan=test_plan,
                    patch_result=state.get("patch_result") or {},
                    verification_report=state.get("verification_report") or {},
                    hydrated_context=state.get("hydrated_context"),
                )
        except CircuitBreakerTrippedError as exc:
            self._record_artifact_error(
                task["ticket_id"], "run_peer_review", exc, state.get("attempt_number")
            )
            return self._trip_breaker(state, exc, "CODE_REVIEW")
        except Exception as exc:
            self._record_artifact_error(
                task["ticket_id"], "run_peer_review", exc, state.get("attempt_number")
            )
            raise

        self._record_node_span(
            state,
            phase="CODE_REVIEW",
            agent_role="peer_reviewer",
            status="OK" if review.approved else "ERROR",
        )
        annotations = self._append_insight_annotations(
            state, "CODE_REVIEW", review.discovered_insights
        )

        rejections = state.get("peer_review_rejections", 0) + (0 if review.approved else 1)
        review_dict = review.model_dump()
        self._record_artifact_json(task["ticket_id"], "05_peer_review.json", review_dict)
        route = route_after_peer_review(
            {
                **state,
                "peer_review_result": review_dict,
                "peer_review_rejections": rejections,
            }
        )
        next_target: Literal[
            "publish_draft_pr", "post_patch_policy_gate", "peer_review_rework", "hitl_escalation"
        ] = (
            "post_patch_policy_gate"
            if (route == "publish_draft_pr" and self.flags.enable_post_patch_policy)
            else route
        )
        diff_sha, latest_diff = self._snapshot_workspace_diff(state)
        self._record_artifact_diff(task["ticket_id"], latest_diff)
        return Command(
            goto=next_target,
            update={
                "peer_review_result": review_dict,
                "peer_review_rejections": rejections,
                "hitl_stage": None if review.approved else "PEER_REVIEW",
                "session_annotations": annotations,
                "pending_diff_sha256": diff_sha,
                "latest_git_diff": latest_diff,
                "status": "PEER_APPROVED" if review.approved else "CODE_REVIEW",
            },
        )

    def peer_review_rework(self, state: BatutaWorkflowState) -> dict[str, Any]:
        review = state.get("peer_review_result") or {}
        next_attempt = state["attempt_number"] + 1
        prev_rank = state["current_rank"]
        next_rank = (
            min(prev_rank + 1, self.deps.model_registry.max_rank)
            if prev_rank < self.deps.model_registry.max_rank
            else prev_rank
        )
        remediation = list(review.get("actionable_remediation") or [])
        annotations = list(state.get("session_annotations") or [])
        for item in remediation:
            annotations.append({"attempt": state["attempt_number"], "peer_review": item})
        return {
            "attempt_number": next_attempt,
            "current_rank": next_rank,
            "escalated_from_rank": prev_rank if next_rank > prev_rank else None,
            "failure_diagnostics": remediation,
            "session_annotations": annotations,
            "status": "IMPLEMENTING",
        }

    def post_patch_policy_gate(
        self, state: BatutaWorkflowState
    ) -> Command[Literal["publish_draft_pr", "hitl_escalation"]]:
        if state.get("policy_gate_approved") is True:
            return Command(goto="publish_draft_pr")

        patch_result = state.get("patch_result") or {}
        ws_path = state.get("workspace_path")
        emit_node_enter(
            "post_patch_policy_gate",
            status="POLICY_CHECK",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
            workspace_path=ws_path,
        )
        all_changed_files = list(
            dict.fromkeys(
                [
                    *(patch_result.get("modified_files") or []),
                    *(patch_result.get("added_test_files") or []),
                    *(DiffSpecValidator.list_workspace_changed_files(ws_path) if ws_path else []),
                ]
            )
        )
        full_git_diff, computed_sha, preview_diff = self._extract_workspace_diff_cached(state)
        diff_sha = computed_sha or state.get("pending_diff_sha256")
        assert self.governance_policy is not None
        triggers = self.governance_policy.evaluate_post_patch_diff(all_changed_files, full_git_diff)
        if triggers:
            return Command(
                goto="hitl_escalation",
                update={
                    "hitl_stage": "POST_PATCH_POLICY",
                    "failure_diagnostics": triggers,
                    "pending_diff_sha256": diff_sha,
                    "latest_git_diff": preview_diff,
                },
            )
        return Command(
            goto="publish_draft_pr",
            update={"pending_diff_sha256": diff_sha, "latest_git_diff": preview_diff},
        )

    def publish_draft_pr(self, state: BatutaWorkflowState) -> dict[str, Any]:
        emit_node_enter(
            "publish_draft_pr",
            status="PUBLISHING_PR",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
            workspace_path=state.get("workspace_path"),
        )
        task = state["task"]
        patch_result = state.get("patch_result") or {}
        routing = ModelBindingMetadata(**patch_result["model_routing"])
        workspace_path = state.get("workspace_path")
        if not workspace_path:
            if self.deps.dry_run_vcs:
                workspace_path = "."
            else:
                raise RuntimeError("Cannot publish PR without an active workspace_path in state.")

        try:
            pr_url = self.deps.pr_publisher.publish(
                workspace_path=workspace_path,
                branch_name=state["branch_name"],
                base_branch=task.get("base_branch", "main"),
                ticket_id=task["ticket_id"],
                title=task["title"],
                routing=routing,
                attempt_number=state["attempt_number"],
                verification_report=state.get("verification_report"),
                patch_result=patch_result,
                deliberation_result=state.get("deliberation_result"),
                peer_review_result=state.get("peer_review_result"),
                dry_run=self.deps.dry_run_vcs,
            )
        except Exception:
            self._cleanup_workspace_if_deferred(state)
            raise
        # Defer workspace cleanup until run_retrospective finishes computing post-patch hashes
        return {
            "pr_url": pr_url,
            "status": "PR_CREATED",
        }

    def hitl_escalation(self, state: BatutaWorkflowState) -> Command[Any]:
        stage = state.get("hitl_stage") or "VERIFICATION"
        emit_node_enter(
            "hitl_escalation",
            status="ESCALATED_HITL",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
            detail=f"Stage: {stage}",
        )
        report = state.get("verification_report") or {}
        gate_results = report.get("gate_results") or []
        gitleaks_failed = any(
            g.get("gate_name") == "GITLEAKS_SECRETS" and not g.get("passed", True)
            for g in gate_results
        )

        is_resuming = _is_resuming_interrupt()
        dedup_key = _interrupt_dedup_key(state, stage)
        preset_sha = state.get("pending_diff_sha256")
        if preset_sha:
            diff_sha256 = preset_sha
            diff_text = (
                state.get("latest_git_diff") or self._extract_workspace_diff_cached(state)[2]
            )
        elif dedup_key in self._snapshotted_diffs:
            diff_sha256, diff_text = self._snapshotted_diffs[dedup_key]
        else:
            _, diff_sha256, diff_text = self._extract_workspace_diff_cached(state)
            self._snapshotted_diffs[dedup_key] = (diff_sha256, diff_text)

        if not is_resuming and state.get("sandbox_id"):
            self.deps.sandbox_manager.destroy(
                state["sandbox_id"],  # type: ignore[arg-type]
                cleanup_workspace=(stage != "POST_PATCH_POLICY"),
            )

        payload = _build_hitl_review_payload(state, stage, gitleaks_failed=gitleaks_failed)
        self._notify_interrupt_once(
            state,
            stage,
            payload,
            is_resuming=is_resuming,
            span_phase=stage,
            span_role="hitl_escalation",
        )

        raw_decision = interrupt(payload.model_dump())
        self._notified_interrupts.discard(dedup_key)
        self._snapshotted_diffs.pop(dedup_key, None)
        decision = HumanApprovalDecision(**raw_decision)
        attestations = self._record_audit_attestation(
            state, stage, decision, diff_sha256=diff_sha256
        )

        base_update: dict[str, Any] = {
            "hitl_decision": decision.model_dump(),
            "latest_git_diff": diff_text,
            "pending_diff_sha256": None,
            "sandbox_id": None,
        }
        if stage != "POST_PATCH_POLICY":
            base_update["workspace_path"] = None
            base_update["workspace_ephemeral"] = False
        if self.flags.enable_telemetry_and_breakers:
            base_update["attestation_records"] = attestations

        return self._route_hitl_decision(
            state,
            stage,
            decision,
            gitleaks_failed=gitleaks_failed,
            base_update=base_update,
        )

    def run_retrospective(self, state: BatutaWorkflowState) -> dict[str, Any]:
        emit_node_enter(
            "run_retrospective",
            status="RETROSPECTIVE",
            rank=state.get("current_rank"),
            attempt=state.get("attempt_number"),
        )
        task = state["task"]
        ticket_id = task["ticket_id"]
        delib = state.get("deliberation_result") or {}
        patch_result = state.get("patch_result") or {}
        report = state.get("verification_report") or {}
        review = state.get("peer_review_result") or {}
        hydrated = state.get("hydrated_context") or {}

        insights: list[CandidateInsight] = [
            CandidateInsight(**item)
            for source in (delib, patch_result, report, review)
            for item in (source.get("discovered_insights") or [])
        ]
        invalidated_ids = list(
            dict.fromkeys(
                eid
                for source in (delib, patch_result, report, review)
                for eid in (source.get("invalidated_knowledge_ids") or [])
            )
        )
        validated_ids: list[str] = []
        if state.get("pr_url"):
            for bucket in ("active", "suspect"):
                for entry in hydrated.get(bucket) or []:
                    eid = entry.get("entry_id")
                    if eid and eid not in invalidated_ids:
                        validated_ids.append(eid)

        self.deps.knowledge_store.record_file_touch(
            touched_files=task["target_files"],
            referenced_entry_ids=validated_ids,
        )

        failure_diags: list[str] = (
            list(report.get("actionable_fix_diagnostics") or [])
            if report and not report.get("overall_passed")
            else []
        )

        try:
            if self.curator_agent is not None:
                ws_candidate = state.get("workspace_path")
                repo_candidate = (
                    ws_candidate
                    if (ws_candidate and Path(ws_candidate).exists())
                    else task.get("repo_url")
                )
                retro_report = self.curator_agent.curate_post_run(
                    ticket_id=ticket_id,
                    repo_path=repo_candidate,
                    target_files=task["target_files"],
                    candidate_insights=insights,
                    invalidated_entry_ids=invalidated_ids,
                    validated_entry_ids=validated_ids,
                    failure_diagnostics=failure_diags or None,
                    session_annotations=state.get("session_annotations") or [],
                    persist=self.deps.persist_knowledge,
                )
            else:
                curator = RetrospectiveCurator(self.deps.knowledge_store)
                retro_report = curator.run_retrospective(
                    ticket_id=ticket_id,
                    candidate_insights=insights,
                    invalidated_entry_ids=invalidated_ids,
                    validated_entry_ids=validated_ids,
                    persist=self.deps.persist_knowledge,
                )
        finally:
            self._cleanup_workspace_if_deferred(state)
            if self.circuit_breaker is not None:
                self.circuit_breaker.clear_ticket_timer(ticket_id)

        final_status = (
            state["status"]
            if state["status"] in ("ESCALATED_HITL", "FAILED", "CIRCUIT_BREAKER_TRIPPED")
            else "RETROSPECTIVE_COMPLETE"
        )
        retro_dict = retro_report.model_dump()
        self._record_artifact_json(ticket_id, "06_retrospective.json", retro_dict)
        return {
            "sandbox_id": None,
            "workspace_ephemeral": False,
            "workspace_path": None,
            "retrospective_report": retro_dict,
            "status": final_status,
        }


def build_workflow_graph(
    deps: WorkflowDependencies,
    checkpointer: Any | None = None,
    options: WorkflowOptions | None = None,
) -> Any:
    """Compiles the Batuta LangGraph workflow state machine."""
    flags = options or WorkflowOptions()
    nodes = WorkflowNodes(deps, flags)

    builder = StateGraph(BatutaWorkflowState)
    builder.add_node("ingest_task", nodes.ingest_task)
    builder.add_node("hydrate_context", nodes.hydrate_context)
    if flags.enable_triage_governance:
        builder.add_node("triage_governance_gate", nodes.triage_governance_gate)
    if flags.enable_deliberation:
        builder.add_node("run_deliberation", nodes.run_deliberation)
    builder.add_node("provision_sandbox", nodes.provision_sandbox)
    builder.add_node("run_implementer", nodes.run_implementer)
    builder.add_node("run_verification", nodes.run_verification)
    builder.add_node("retry_same_rank", nodes.retry_same_rank)
    builder.add_node("step_up_next_rank", nodes.step_up_next_rank)
    if flags.enable_peer_review:
        builder.add_node("run_peer_review", nodes.run_peer_review)
        builder.add_node("peer_review_rework", nodes.peer_review_rework)
    if flags.enable_post_patch_policy:
        builder.add_node("post_patch_policy_gate", nodes.post_patch_policy_gate)
    builder.add_node("publish_draft_pr", nodes.publish_draft_pr)
    builder.add_node("hitl_escalation", nodes.hitl_escalation)
    builder.add_node("run_retrospective", nodes.run_retrospective)

    builder.add_edge(START, "ingest_task")
    builder.add_edge("ingest_task", "hydrate_context")
    if flags.enable_triage_governance:
        builder.add_edge("hydrate_context", "triage_governance_gate")
    elif flags.enable_deliberation:
        builder.add_edge("hydrate_context", "run_deliberation")
    else:
        builder.add_edge("hydrate_context", "provision_sandbox")

    builder.add_edge("provision_sandbox", "run_implementer")
    builder.add_edge("retry_same_rank", "run_implementer")
    builder.add_edge("step_up_next_rank", "run_implementer")
    if flags.enable_peer_review:
        builder.add_edge("peer_review_rework", "run_implementer")
    builder.add_edge("publish_draft_pr", "run_retrospective")
    builder.add_edge("run_retrospective", END)

    return builder.compile(checkpointer=checkpointer)
