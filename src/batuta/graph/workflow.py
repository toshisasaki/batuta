import hashlib
import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from batuta.backlog.scheduler import PreemptionCoordinator
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.deliberation.schemas import ImplementationSpec, TestPlan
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
    BatutaPhase1State,
    BatutaWorkflowState,
    HumanApprovalDecision,
    InterruptReviewPayload,
    Phase1TaskInput,
)
from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
from batuta.knowledge.retrospective import RetrospectiveCurator
from batuta.knowledge.schemas import CandidateInsight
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
    state: BatutaPhase1State,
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
    state: BatutaPhase1State,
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
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
            await saver.setup()
            yield saver
    elif sqlite_path and str(sqlite_path) != ":memory:":
        from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver

        yield SqliteCheckpointSaver(sqlite_path)
    else:
        from langgraph.checkpoint.memory import MemorySaver

        yield MemorySaver()


def build_phase1_graph(
    deps: WorkflowDependencies,
    checkpointer: Any | None = None,
) -> Any:
    """Compiles the Phase 1 LangGraph state machine."""

    def ingest_task(state: BatutaPhase1State) -> dict[str, Any]:
        task_obj = Phase1TaskInput(**state["task"])
        return {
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

    def hydrate_context(state: BatutaPhase1State) -> dict[str, Any]:
        task = state["task"]
        target_files = task["target_files"]
        repo_url = task["repo_url"]

        blob_shas: dict[str, str] = {}
        if Path(repo_url).exists():
            blob_shas = deps.knowledge_store.compute_git_blob_shas(repo_url, target_files)

        hydrated = deps.knowledge_store.hydrate_for_files(
            target_files, current_blob_shas=blob_shas or None
        )
        quirks = deps.knowledge_store.load_quirks_markdown()

        annotations = list(state.get("session_annotations") or [])
        suspect_ids = [e.entry_id for e in hydrated["suspect"]]
        if suspect_ids:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="HYDRATE",
                    attempt=state["attempt_number"],
                    message=f"Flagged SUSPECT knowledge entries on hydration: {', '.join(suspect_ids)}",
                    target_files=target_files,
                    suspect_entry_ids=suspect_ids,
                )
            )

        return {
            "hydrated_context": {
                "active": [e.model_dump() for e in hydrated["active"]],
                "suspect": [e.model_dump() for e in hydrated["suspect"]],
                "quirks_markdown": quirks,
            },
            "session_annotations": annotations,
            "status": "CONTEXT_HYDRATED",
        }

    def provision_sandbox(state: BatutaPhase1State) -> dict[str, Any]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        branch_name = state["branch_name"]

        if deps.sandbox_manager.dry_run:
            ws_path = tempfile.mkdtemp(prefix=f"batuta-dryrun-{ticket_id}-")
            ephemeral = True
        else:
            ws_path = deps.sandbox_manager.prepare_workspace(
                repo_url=task["repo_url"],
                base_branch=task.get("base_branch", "main"),
                branch_name=branch_name,
                ticket_id=ticket_id,
            )
            ephemeral = True

        socket_dir = str(deps.proxy.socket_dir) if deps.proxy and deps.proxy.socket_dir else None
        session = deps.sandbox_manager.provision(
            ticket_id=ticket_id,
            workspace_path=ws_path,
            branch_name=branch_name,
            driver=deps.driver_override,
            proxy_socket_dir=socket_dir,
            ephemeral_workspace=ephemeral,
        )
        return {
            "sandbox_id": session.sandbox_id,
            "workspace_path": session.workspace_path,
            "status": "SANDBOX_READY",
        }

    def run_implementer(state: BatutaPhase1State) -> dict[str, Any]:
        task = state["task"]
        sandbox_id = state["sandbox_id"]
        assert sandbox_id is not None

        patch_result = deps.coding_harness.execute_patch(
            ticket_id=task["ticket_id"],
            title=task["title"],
            description=task["description"],
            target_files=task["target_files"],
            current_rank=state["current_rank"],
            attempt_number=state["attempt_number"],
            sandbox_manager=deps.sandbox_manager,
            session_id=sandbox_id,
            model_registry=deps.model_registry,
            proxy=deps.proxy,
            hydrated_context=state.get("hydrated_context"),
            failure_diagnostics=state.get("failure_diagnostics") or None,
            escalated_from_rank=state.get("escalated_from_rank"),
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in patch_result.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="IMPLEMENT",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        return {
            "patch_result": patch_result.model_dump(),
            "session_annotations": annotations,
            "status": "IMPLEMENTING",
        }

    def run_verification(state: BatutaPhase1State) -> dict[str, Any]:
        task = state["task"]
        sandbox_id = state["sandbox_id"]
        assert sandbox_id is not None

        report = deps.gate_runner.run_in_sandbox(
            ticket_id=task["ticket_id"],
            attempt_number=state["attempt_number"],
            current_rank=state["current_rank"],
            task=task,
            sandbox_manager=deps.sandbox_manager,
            session_id=sandbox_id,
            model_registry=deps.model_registry,
        )
        return {
            "verification_report": report.model_dump(),
            "status": "VERIFYING",
        }

    def retry_same_rank(state: BatutaPhase1State) -> dict[str, Any]:
        update = apply_retry_transition(
            state, step_up=False, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = None
        return update

    def step_up_next_rank(state: BatutaPhase1State) -> dict[str, Any]:
        prev_rank = state["current_rank"]
        update = apply_retry_transition(
            state, step_up=True, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = prev_rank
        return update

    def publish_draft_pr(state: BatutaPhase1State) -> dict[str, Any]:
        task = state["task"]
        patch_result = state.get("patch_result") or {}
        routing = ModelBindingMetadata(**patch_result["model_routing"])
        workspace_path = state.get("workspace_path") or "."

        pr_url = deps.pr_publisher.publish(
            workspace_path=workspace_path,
            branch_name=state["branch_name"],
            base_branch=task.get("base_branch", "main"),
            ticket_id=task["ticket_id"],
            title=task["title"],
            routing=routing,
            attempt_number=state["attempt_number"],
            verification_report=state.get("verification_report"),
            patch_result=patch_result,
            dry_run=deps.dry_run_vcs,
        )
        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]

        return {
            "pr_url": pr_url,
            "status": "PR_CREATED",
        }

    def hitl_escalation(
        state: BatutaPhase1State,
    ) -> Command[Literal["provision_sandbox", "run_retrospective"]]:
        task = state["task"]
        report = state.get("verification_report") or {}
        gate_results = report.get("gate_results") or []
        gitleaks_failed = any(
            g.get("gate_name") == "GITLEAKS_SECRETS" and not g.get("passed", True)
            for g in gate_results
        )

        if gitleaks_failed:
            risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = "CRITICAL"
            trigger_reason = (
                "GITLEAKS_SECRETS detected exposed secret in workspace; branch push blocked."
            )
        else:
            risk_level = "HIGH"
            trigger_reason = (
                f"Verification failed after {state['attempt_number']} attempts "
                f"(rank={state['current_rank']})."
            )

        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]

        patch_result = state.get("patch_result") or {}
        mod_files = patch_result.get("modified_files") or []
        diagnostics = report.get("actionable_fix_diagnostics") or []

        payload = InterruptReviewPayload(
            thread_id=state["thread_id"],
            ticket_id=task["ticket_id"],
            trigger_reason=trigger_reason,
            risk_level=risk_level,
            architectural_summary=f"Target files: {', '.join(task['target_files'])}",
            security_verdict_summary="; ".join(diagnostics) if diagnostics else "No diagnostics.",
            diff_stat_summary=f"Modified {len(mod_files)} file(s): {', '.join(mod_files)}",
        )

        raw_decision = interrupt(payload.model_dump())
        decision = HumanApprovalDecision(**raw_decision)

        if decision.decision == "REVISE" and not gitleaks_failed:
            new_diags = list(state.get("failure_diagnostics") or [])
            if decision.revision_instructions:
                new_diags.append(f"[HITL_REVISION]: {decision.revision_instructions}")
            return Command(
                goto="provision_sandbox",
                update={
                    "hitl_decision": decision.model_dump(),
                    "failure_diagnostics": new_diags,
                    "attempt_number": 1,
                    "status": "IMPLEMENTING",
                },
            )

        terminal_status: Literal["ESCALATED_HITL", "FAILED"] = (
            "FAILED" if decision.decision == "ABORT" else "ESCALATED_HITL"
        )
        return Command(
            goto="run_retrospective",
            update={
                "hitl_decision": decision.model_dump(),
                "status": terminal_status,
            },
        )

    def run_retrospective(state: BatutaPhase1State) -> dict[str, Any]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        patch_result = state.get("patch_result") or {}
        report = state.get("verification_report") or {}
        hydrated = state.get("hydrated_context") or {}

        insights: list[CandidateInsight] = [
            CandidateInsight(**item) for item in (patch_result.get("discovered_insights") or [])
        ]
        insights.extend(
            CandidateInsight(**item) for item in (report.get("discovered_insights") or [])
        )

        if report and not report.get("overall_passed") and not insights:
            diags = report.get("actionable_fix_diagnostics") or []
            if diags:
                insights.append(
                    CandidateInsight(
                        category="FAILURE_LESSON",
                        target_files=task["target_files"],
                        summary=f"Verification failed on {ticket_id} (attempt {state['attempt_number']})",
                        evidence="; ".join(diags)[:400],
                    )
                )

        invalidated_ids = list(
            dict.fromkeys(
                [
                    *(patch_result.get("invalidated_knowledge_ids") or []),
                    *(report.get("invalidated_knowledge_ids") or []),
                ]
            )
        )
        validated_ids: list[str] = []
        if state.get("pr_url"):
            for bucket in ("active", "suspect"):
                for entry in hydrated.get(bucket) or []:
                    eid = entry.get("entry_id")
                    if eid and eid not in invalidated_ids:
                        validated_ids.append(eid)

        deps.knowledge_store.record_file_touch(
            touched_files=task["target_files"],
            referenced_entry_ids=validated_ids,
        )

        blob_shas: dict[str, str] = {}
        repo_candidate = state.get("workspace_path") or task.get("repo_url")
        if repo_candidate and Path(repo_candidate).exists():
            blob_shas = deps.knowledge_store.compute_git_blob_shas(
                repo_candidate, task["target_files"]
            )

        curator = RetrospectiveCurator(deps.knowledge_store)
        retro_report = curator.run_retrospective(
            ticket_id=ticket_id,
            candidate_insights=insights,
            invalidated_entry_ids=invalidated_ids,
            validated_entry_ids=validated_ids,
            persist=deps.persist_knowledge,
            session_annotations=state.get("session_annotations") or [],
            current_blob_shas=blob_shas or None,
        )

        final_status = (
            state["status"]
            if state["status"] in ("ESCALATED_HITL", "FAILED")
            else "RETROSPECTIVE_COMPLETE"
        )
        return {
            "retrospective_report": retro_report.model_dump(),
            "status": final_status,
        }

    def _route(
        state: BatutaPhase1State,
    ) -> Literal["publish_draft_pr", "hitl_escalation", "retry_same_rank", "step_up_next_rank"]:
        return route_after_verification(state, max_configured_rank=deps.model_registry.max_rank)

    builder = StateGraph(BatutaPhase1State)
    builder.add_node("ingest_task", ingest_task)
    builder.add_node("hydrate_context", hydrate_context)
    builder.add_node("provision_sandbox", provision_sandbox)
    builder.add_node("run_implementer", run_implementer)
    builder.add_node("run_verification", run_verification)
    builder.add_node("retry_same_rank", retry_same_rank)
    builder.add_node("step_up_next_rank", step_up_next_rank)
    builder.add_node("publish_draft_pr", publish_draft_pr)
    builder.add_node("hitl_escalation", hitl_escalation)
    builder.add_node("run_retrospective", run_retrospective)

    builder.add_edge(START, "ingest_task")
    builder.add_edge("ingest_task", "hydrate_context")
    builder.add_edge("hydrate_context", "provision_sandbox")
    builder.add_edge("provision_sandbox", "run_implementer")
    builder.add_edge("run_implementer", "run_verification")
    builder.add_conditional_edges(
        "run_verification",
        _route,
        {
            "publish_draft_pr": "publish_draft_pr",
            "hitl_escalation": "hitl_escalation",
            "retry_same_rank": "retry_same_rank",
            "step_up_next_rank": "step_up_next_rank",
        },
    )
    builder.add_edge("retry_same_rank", "run_implementer")
    builder.add_edge("step_up_next_rank", "run_implementer")
    builder.add_edge("publish_draft_pr", "run_retrospective")
    builder.add_edge("run_retrospective", END)

    return builder.compile(checkpointer=checkpointer)


def build_phase2_graph(
    deps: WorkflowDependencies,
    checkpointer: Any | None = None,
) -> Any:
    """Compiles the Phase 2 LangGraph state machine with Deliberation Plane & Peer Review Gate."""
    orchestrator = deps.deliberation_orchestrator or BatutaGroupChatOrchestrator(
        deps.model_registry, dry_run=deps.sandbox_manager.dry_run
    )
    reviewer = deps.peer_reviewer or PostImplementationPeerReviewer(
        deps.model_registry, dry_run=deps.sandbox_manager.dry_run
    )

    def ingest_task(state: BatutaWorkflowState) -> dict[str, Any]:
        task_obj = Phase1TaskInput(**state["task"])
        return {
            "task": task_obj.model_dump(),
            "thread_id": state.get("thread_id") or f"batuta-{task_obj.ticket_id}",
            "branch_name": state.get("branch_name") or f"batuta/{task_obj.ticket_id}",
            "current_rank": task_obj.initial_rank,
            "attempt_number": 1,
            "failure_diagnostics": [],
            "session_annotations": list(state.get("session_annotations") or []),
            "escalated_from_rank": None,
            "peer_review_rejections": 0,
            "hitl_stage": None,
            "status": "INGESTED",
        }

    def hydrate_context(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        target_files = task["target_files"]
        repo_url = task["repo_url"]

        blob_shas: dict[str, str] = {}
        if Path(repo_url).exists():
            blob_shas = deps.knowledge_store.compute_git_blob_shas(repo_url, target_files)

        hydrated = deps.knowledge_store.hydrate_for_files(
            target_files, current_blob_shas=blob_shas or None
        )
        quirks = deps.knowledge_store.load_quirks_markdown()

        annotations = list(state.get("session_annotations") or [])
        suspect_ids = [e.entry_id for e in hydrated["suspect"]]
        if suspect_ids:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="HYDRATE",
                    attempt=state["attempt_number"],
                    message=(
                        f"Flagged SUSPECT knowledge entries on hydration: {', '.join(suspect_ids)}"
                    ),
                    target_files=target_files,
                    suspect_entry_ids=suspect_ids,
                )
            )

        return {
            "hydrated_context": {
                "active": [e.model_dump() for e in hydrated["active"]],
                "suspect": [e.model_dump() for e in hydrated["suspect"]],
                "quirks_markdown": quirks,
            },
            "session_annotations": annotations,
            "status": "CONTEXT_HYDRATED",
        }

    def run_deliberation(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        repo_path = task["repo_url"] if Path(task["repo_url"]).exists() else None
        result = orchestrator.run_debate(
            ticket_id=task["ticket_id"],
            title=task["title"],
            description=task["description"],
            target_files=task["target_files"],
            repo_path=repo_path,
            hydrated_context=state.get("hydrated_context"),
            human_revision_notes=state.get("human_debate_guidance"),
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in result.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="DEBATE",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        next_rank = state["current_rank"]
        if result.implementation_spec is not None:
            next_rank = min(
                max(state["current_rank"], result.implementation_spec.implementer_min_rank),
                deps.model_registry.max_rank,
            )

        hitl_stage: Literal["DEBATE_DEADLOCK", "BREAKING_CHANGE"] | None = None
        if not result.converged:
            hitl_stage = "DEBATE_DEADLOCK"
        elif result.requires_breaking_change_hitl:
            hitl_stage = "BREAKING_CHANGE"

        status: Literal["SPEC_APPROVED", "DEBATING"] = (
            "SPEC_APPROVED"
            if (result.converged and not result.requires_breaking_change_hitl)
            else "DEBATING"
        )

        return {
            "deliberation_result": result.model_dump(),
            "implementation_spec": (
                result.implementation_spec.model_dump() if result.implementation_spec else None
            ),
            "test_plan": result.test_plan.model_dump() if result.test_plan else None,
            "design_audit_verdict": (
                result.audit_verdict.model_dump() if result.audit_verdict else None
            ),
            "current_rank": next_rank,
            "hitl_stage": hitl_stage,
            "session_annotations": annotations,
            "status": status,
        }

    def provision_sandbox(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        branch_name = state["branch_name"]

        if deps.sandbox_manager.dry_run:
            ws_path = tempfile.mkdtemp(prefix=f"batuta-dryrun-{ticket_id}-")
            ephemeral = True
        else:
            ws_path = deps.sandbox_manager.prepare_workspace(
                repo_url=task["repo_url"],
                base_branch=task.get("base_branch", "main"),
                branch_name=branch_name,
                ticket_id=ticket_id,
            )
            ephemeral = True

        socket_dir = str(deps.proxy.socket_dir) if deps.proxy and deps.proxy.socket_dir else None
        session = deps.sandbox_manager.provision(
            ticket_id=ticket_id,
            workspace_path=ws_path,
            branch_name=branch_name,
            driver=deps.driver_override,
            proxy_socket_dir=socket_dir,
            ephemeral_workspace=ephemeral,
        )
        return {
            "sandbox_id": session.sandbox_id,
            "workspace_path": session.workspace_path,
            "status": "SANDBOX_READY",
        }

    def run_implementer(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        sandbox_id = state["sandbox_id"]
        assert sandbox_id is not None

        patch_result = deps.coding_harness.execute_patch(
            ticket_id=task["ticket_id"],
            title=task["title"],
            description=task["description"],
            target_files=task["target_files"],
            current_rank=state["current_rank"],
            attempt_number=state["attempt_number"],
            sandbox_manager=deps.sandbox_manager,
            session_id=sandbox_id,
            model_registry=deps.model_registry,
            proxy=deps.proxy,
            hydrated_context=state.get("hydrated_context"),
            failure_diagnostics=state.get("failure_diagnostics") or None,
            escalated_from_rank=state.get("escalated_from_rank"),
            implementation_spec=state.get("implementation_spec"),
            test_plan=state.get("test_plan"),
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in patch_result.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="IMPLEMENT",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        return {
            "patch_result": patch_result.model_dump(),
            "session_annotations": annotations,
            "status": "IMPLEMENTING",
        }

    def run_verification(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        sandbox_id = state["sandbox_id"]
        assert sandbox_id is not None

        report = deps.gate_runner.run_in_sandbox(
            ticket_id=task["ticket_id"],
            attempt_number=state["attempt_number"],
            current_rank=state["current_rank"],
            task=task,
            sandbox_manager=deps.sandbox_manager,
            session_id=sandbox_id,
            model_registry=deps.model_registry,
            test_plan=state.get("test_plan"),
        )
        report_dict = report.model_dump()
        next_route = route_after_verification(
            {**state, "verification_report": report_dict},
            max_configured_rank=deps.model_registry.max_rank,
        )
        hitl_stage = "VERIFICATION" if next_route == "hitl_escalation" else None
        return {
            "verification_report": report_dict,
            "hitl_stage": hitl_stage,
            "status": "VERIFYING",
        }

    def retry_same_rank(state: BatutaWorkflowState) -> dict[str, Any]:
        update = apply_retry_transition(
            state, step_up=False, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = None
        return update

    def step_up_next_rank(state: BatutaWorkflowState) -> dict[str, Any]:
        prev_rank = state["current_rank"]
        update = apply_retry_transition(
            state, step_up=True, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = prev_rank
        return update

    def run_peer_review(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        spec_dict = state.get("implementation_spec")
        tp_dict = state.get("test_plan")
        assert spec_dict is not None and tp_dict is not None
        spec = ImplementationSpec(**spec_dict)
        test_plan = TestPlan(**tp_dict)

        review = reviewer.review_patch(
            ticket_id=task["ticket_id"],
            workspace_path=state.get("workspace_path") or ".",
            spec=spec,
            test_plan=test_plan,
            patch_result=state.get("patch_result") or {},
            verification_report=state.get("verification_report") or {},
            hydrated_context=state.get("hydrated_context"),
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in review.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="CODE_REVIEW",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        rejections = state.get("peer_review_rejections", 0) + (0 if review.approved else 1)
        return {
            "peer_review_result": review.model_dump(),
            "peer_review_rejections": rejections,
            "hitl_stage": None if review.approved else "PEER_REVIEW",
            "session_annotations": annotations,
            "status": "PEER_APPROVED" if review.approved else "CODE_REVIEW",
        }

    def peer_review_rework(state: BatutaWorkflowState) -> dict[str, Any]:
        review = state.get("peer_review_result") or {}
        next_attempt = state["attempt_number"] + 1
        prev_rank = state["current_rank"]
        next_rank = (
            min(prev_rank + 1, deps.model_registry.max_rank)
            if prev_rank < deps.model_registry.max_rank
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

    def publish_draft_pr(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        patch_result = state.get("patch_result") or {}
        routing = ModelBindingMetadata(**patch_result["model_routing"])
        workspace_path = state.get("workspace_path") or "."

        pr_url = deps.pr_publisher.publish(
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
            dry_run=deps.dry_run_vcs,
        )
        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]

        return {
            "pr_url": pr_url,
            "status": "PR_CREATED",
        }

    def hitl_escalation(
        state: BatutaWorkflowState,
    ) -> Command[Literal["run_deliberation", "provision_sandbox", "run_retrospective"]]:
        task = state["task"]
        stage = state.get("hitl_stage")
        report = state.get("verification_report") or {}
        gate_results = report.get("gate_results") or []
        gitleaks_failed = any(
            g.get("gate_name") == "GITLEAKS_SECRETS" and not g.get("passed", True)
            for g in gate_results
        )

        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]

        delib = state.get("deliberation_result") or {}
        spec = state.get("implementation_spec") or {}
        review = state.get("peer_review_result") or {}
        patch_result = state.get("patch_result") or {}
        mod_files = patch_result.get("modified_files") or []

        if stage == "DEBATE_DEADLOCK":
            risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = "HIGH"
            trigger_reason = (
                delib.get("deadlock_reason")
                or "Deliberation reached 6-turn limit without unanimous 3-way sign-off."
            )
            security_summary = (state.get("design_audit_verdict") or {}).get(
                "veto_reason"
            ) or "Design consensus not reached."
        elif stage == "BREAKING_CHANGE":
            risk_level = "HIGH"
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
            risk_level = "HIGH"
            trigger_reason = (
                f"Verification failed after {state['attempt_number']} attempts "
                f"(rank={state['current_rank']})."
            )
            diags = report.get("actionable_fix_diagnostics") or []
            security_summary = "; ".join(diags) if diags else "No diagnostics."

        arch_summary = spec.get("architectural_summary") or (
            f"Target files: {', '.join(task['target_files'])}"
        )
        payload = InterruptReviewPayload(
            thread_id=state["thread_id"],
            ticket_id=task["ticket_id"],
            trigger_reason=trigger_reason,
            risk_level=risk_level,
            architectural_summary=arch_summary,
            security_verdict_summary=security_summary,
            diff_stat_summary=f"Modified {len(mod_files)} file(s): {', '.join(mod_files)}",
        )

        raw_decision = interrupt(payload.model_dump())
        decision = HumanApprovalDecision(**raw_decision)

        if decision.decision == "ABORT":
            return Command(
                goto="run_retrospective",
                update={
                    "hitl_decision": decision.model_dump(),
                    "status": "FAILED",
                },
            )

        if stage == "BREAKING_CHANGE" and decision.decision == "APPROVE":
            return Command(
                goto="provision_sandbox",
                update={
                    "hitl_decision": decision.model_dump(),
                    "hitl_stage": None,
                    "status": "SPEC_APPROVED",
                },
            )

        if stage == "DEBATE_DEADLOCK" and decision.decision == "REVISE":
            return Command(
                goto="run_deliberation",
                update={
                    "hitl_decision": decision.model_dump(),
                    "human_debate_guidance": decision.revision_instructions,
                    "hitl_stage": None,
                    "status": "DEBATING",
                },
            )

        if (
            stage in ("VERIFICATION", "PEER_REVIEW")
            and decision.decision == "REVISE"
            and not gitleaks_failed
        ):
            new_diags = list(state.get("failure_diagnostics") or [])
            if decision.revision_instructions:
                new_diags.append(f"[HITL_REVISION]: {decision.revision_instructions}")
            return Command(
                goto="provision_sandbox",
                update={
                    "hitl_decision": decision.model_dump(),
                    "failure_diagnostics": new_diags,
                    "attempt_number": 1,
                    "peer_review_rejections": 0,
                    "hitl_stage": None,
                    "status": "IMPLEMENTING",
                },
            )

        return Command(
            goto="run_retrospective",
            update={
                "hitl_decision": decision.model_dump(),
                "status": "ESCALATED_HITL",
            },
        )

    def run_retrospective(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        delib = state.get("deliberation_result") or {}
        patch_result = state.get("patch_result") or {}
        report = state.get("verification_report") or {}
        review = state.get("peer_review_result") or {}
        hydrated = state.get("hydrated_context") or {}

        insights: list[CandidateInsight] = []
        for source in (delib, patch_result, report, review):
            for item in source.get("discovered_insights") or []:
                insights.append(CandidateInsight(**item))

        if report and not report.get("overall_passed") and not insights:
            diags = report.get("actionable_fix_diagnostics") or []
            if diags:
                insights.append(
                    CandidateInsight(
                        category="FAILURE_LESSON",
                        target_files=task["target_files"],
                        summary=f"Verification failed on {ticket_id} (attempt {state['attempt_number']})",
                        evidence="; ".join(diags)[:400],
                    )
                )

        invalidated_ids = list(
            dict.fromkeys(
                [
                    *(delib.get("invalidated_knowledge_ids") or []),
                    *(patch_result.get("invalidated_knowledge_ids") or []),
                    *(report.get("invalidated_knowledge_ids") or []),
                    *(review.get("invalidated_knowledge_ids") or []),
                ]
            )
        )
        validated_ids: list[str] = []
        if state.get("pr_url"):
            for bucket in ("active", "suspect"):
                for entry in hydrated.get(bucket) or []:
                    eid = entry.get("entry_id")
                    if eid and eid not in invalidated_ids:
                        validated_ids.append(eid)

        deps.knowledge_store.record_file_touch(
            touched_files=task["target_files"],
            referenced_entry_ids=validated_ids,
        )

        blob_shas: dict[str, str] = {}
        repo_candidate = state.get("workspace_path") or task.get("repo_url")
        if repo_candidate and Path(repo_candidate).exists():
            blob_shas = deps.knowledge_store.compute_git_blob_shas(
                repo_candidate, task["target_files"]
            )

        curator = RetrospectiveCurator(deps.knowledge_store)
        retro_report = curator.run_retrospective(
            ticket_id=ticket_id,
            candidate_insights=insights,
            invalidated_entry_ids=invalidated_ids,
            validated_entry_ids=validated_ids,
            persist=deps.persist_knowledge,
            session_annotations=state.get("session_annotations") or [],
            current_blob_shas=blob_shas or None,
        )

        final_status = (
            state["status"]
            if state["status"] in ("ESCALATED_HITL", "FAILED")
            else "RETROSPECTIVE_COMPLETE"
        )
        return {
            "retrospective_report": retro_report.model_dump(),
            "status": final_status,
        }

    def _route_verification_p2(
        state: BatutaWorkflowState,
    ) -> Literal["run_peer_review", "hitl_escalation", "retry_same_rank", "step_up_next_rank"]:
        route = route_after_verification(state, max_configured_rank=deps.model_registry.max_rank)
        if route == "publish_draft_pr":
            return "run_peer_review"
        return route

    builder = StateGraph(BatutaWorkflowState)
    builder.add_node("ingest_task", ingest_task)
    builder.add_node("hydrate_context", hydrate_context)
    builder.add_node("run_deliberation", run_deliberation)
    builder.add_node("provision_sandbox", provision_sandbox)
    builder.add_node("run_implementer", run_implementer)
    builder.add_node("run_verification", run_verification)
    builder.add_node("retry_same_rank", retry_same_rank)
    builder.add_node("step_up_next_rank", step_up_next_rank)
    builder.add_node("run_peer_review", run_peer_review)
    builder.add_node("peer_review_rework", peer_review_rework)
    builder.add_node("publish_draft_pr", publish_draft_pr)
    builder.add_node("hitl_escalation", hitl_escalation)
    builder.add_node("run_retrospective", run_retrospective)

    builder.add_edge(START, "ingest_task")
    builder.add_edge("ingest_task", "hydrate_context")
    builder.add_edge("hydrate_context", "run_deliberation")
    builder.add_conditional_edges(
        "run_deliberation",
        route_after_deliberation,
        {
            "provision_sandbox": "provision_sandbox",
            "hitl_escalation": "hitl_escalation",
        },
    )
    builder.add_edge("provision_sandbox", "run_implementer")
    builder.add_edge("run_implementer", "run_verification")
    builder.add_conditional_edges(
        "run_verification",
        _route_verification_p2,
        {
            "run_peer_review": "run_peer_review",
            "hitl_escalation": "hitl_escalation",
            "retry_same_rank": "retry_same_rank",
            "step_up_next_rank": "step_up_next_rank",
        },
    )
    builder.add_edge("retry_same_rank", "run_implementer")
    builder.add_edge("step_up_next_rank", "run_implementer")
    builder.add_conditional_edges(
        "run_peer_review",
        route_after_peer_review,
        {
            "publish_draft_pr": "publish_draft_pr",
            "peer_review_rework": "peer_review_rework",
            "hitl_escalation": "hitl_escalation",
        },
    )
    builder.add_edge("peer_review_rework", "run_implementer")
    builder.add_edge("publish_draft_pr", "run_retrospective")
    builder.add_edge("run_retrospective", END)

    return builder.compile(checkpointer=checkpointer)


def build_phase3_graph(
    deps: WorkflowDependencies,
    checkpointer: Any | None = None,
) -> Any:
    """Compiles the Phase 3 LangGraph state machine with Governance, Preemption & Curator."""
    orchestrator = deps.deliberation_orchestrator or BatutaGroupChatOrchestrator(
        deps.model_registry, dry_run=deps.sandbox_manager.dry_run
    )
    reviewer = deps.peer_reviewer or PostImplementationPeerReviewer(
        deps.model_registry, dry_run=deps.sandbox_manager.dry_run
    )
    curator_agent = deps.curator_agent or RetrospectiveCuratorAgent(
        deps.knowledge_store,
        model_registry=deps.model_registry,
        dry_run=deps.sandbox_manager.dry_run,
    )

    def _provision_fresh_sandbox(state: BatutaWorkflowState) -> tuple[str, str]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        branch_name = state["branch_name"]
        if deps.sandbox_manager.dry_run:
            ws_path = tempfile.mkdtemp(prefix=f"batuta-dryrun-{ticket_id}-")
            ephemeral = True
        else:
            ws_path = deps.sandbox_manager.prepare_workspace(
                repo_url=task["repo_url"],
                base_branch=task.get("base_branch", "main"),
                branch_name=branch_name,
                ticket_id=ticket_id,
            )
            ephemeral = True

        socket_dir = str(deps.proxy.socket_dir) if deps.proxy and deps.proxy.socket_dir else None
        session = deps.sandbox_manager.provision(
            ticket_id=ticket_id,
            workspace_path=ws_path,
            branch_name=branch_name,
            driver=deps.driver_override,
            proxy_socket_dir=socket_dir,
            ephemeral_workspace=ephemeral,
        )
        return session.sandbox_id, session.workspace_path

    def _check_preemption(state: BatutaWorkflowState, paused_before_node: str) -> bool:
        """Cooperatively pauses TRACK_B_BUG via interrupt() when TRACK_A_FEATURE arrives."""
        if (
            state.get("track") == "TRACK_B_BUG"
            and deps.preemption_coordinator is not None
            and deps.preemption_coordinator.should_preempt_track_b()
        ):
            if state.get("sandbox_id"):
                deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]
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

    def ingest_task(state: BatutaWorkflowState) -> dict[str, Any]:
        task_obj = Phase1TaskInput(**state["task"])
        return {
            "task": task_obj.model_dump(),
            "thread_id": state.get("thread_id") or f"batuta-{task_obj.ticket_id}",
            "branch_name": state.get("branch_name") or f"batuta/{task_obj.ticket_id}",
            "current_rank": task_obj.initial_rank,
            "attempt_number": 1,
            "failure_diagnostics": [],
            "session_annotations": list(state.get("session_annotations") or []),
            "escalated_from_rank": None,
            "peer_review_rejections": 0,
            "hitl_stage": None,
            "preempted_at_node": None,
            "status": "INGESTED",
        }

    def hydrate_context(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        target_files = task["target_files"]
        repo_url = task["repo_url"]

        blob_shas: dict[str, str] = {}
        ast_hashes: dict[str, str] = {}
        if Path(repo_url).exists():
            blob_shas = deps.knowledge_store.compute_git_blob_shas(repo_url, target_files)
            ast_hashes = deps.knowledge_store.compute_ast_symbol_hashes(repo_url, target_files)

        hydrated = deps.knowledge_store.hydrate_for_files(
            target_files,
            current_blob_shas=blob_shas or None,
            current_ast_hashes=ast_hashes or None,
        )
        quirks = deps.knowledge_store.load_quirks_markdown()

        annotations = list(state.get("session_annotations") or [])
        suspect_ids = [e.entry_id for e in hydrated["suspect"]]
        if suspect_ids:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="HYDRATE",
                    attempt=state["attempt_number"],
                    message=(
                        f"Flagged SUSPECT knowledge entries on hydration: {', '.join(suspect_ids)}"
                    ),
                    target_files=target_files,
                    suspect_entry_ids=suspect_ids,
                )
            )

        return {
            "hydrated_context": {
                "active": [e.model_dump() for e in hydrated["active"]],
                "suspect": [e.model_dump() for e in hydrated["suspect"]],
                "quirks_markdown": quirks,
            },
            "session_annotations": annotations,
            "status": "CONTEXT_HYDRATED",
        }

    def triage_governance_gate(
        state: BatutaWorkflowState,
    ) -> Command[Literal["run_deliberation", "run_retrospective"]]:
        if state.get("requires_triage_hitl") is True and not state.get("triage_approved"):
            task = state["task"]
            payload = InterruptReviewPayload(
                thread_id=state["thread_id"],
                ticket_id=task["ticket_id"],
                trigger_reason=(
                    "Sensitive module touched (auth/schema/CI); governance approval required."
                ),
                risk_level="HIGH",
                architectural_summary=f"Target files: {', '.join(task['target_files'])}",
                security_verdict_summary="Pre-deliberation sensitive-module governance gate.",
                diff_stat_summary="No changes applied yet.",
            )
            raw_decision = interrupt(payload.model_dump())
            decision = HumanApprovalDecision(**raw_decision)
            if decision.decision == "ABORT":
                return Command(
                    goto="run_retrospective",
                    update={
                        "hitl_decision": decision.model_dump(),
                        "hitl_stage": "TRIAGE_GOVERNANCE",
                        "status": "FAILED",
                    },
                )
            return Command(
                goto="run_deliberation",
                update={
                    "hitl_decision": decision.model_dump(),
                    "triage_approved": True,
                    "hitl_stage": None,
                },
            )
        return Command(goto="run_deliberation")

    def run_deliberation(state: BatutaWorkflowState) -> dict[str, Any]:
        _check_preemption(state, "run_deliberation")

        task = state["task"]
        repo_path = task["repo_url"] if Path(task["repo_url"]).exists() else None
        result = orchestrator.run_debate(
            ticket_id=task["ticket_id"],
            title=task["title"],
            description=task["description"],
            target_files=task["target_files"],
            repo_path=repo_path,
            hydrated_context=state.get("hydrated_context"),
            human_revision_notes=state.get("human_debate_guidance"),
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in result.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="DEBATE",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        next_rank = state["current_rank"]
        if result.implementation_spec is not None:
            next_rank = min(
                max(state["current_rank"], result.implementation_spec.implementer_min_rank),
                deps.model_registry.max_rank,
            )

        hitl_stage: Literal["DEBATE_DEADLOCK", "BREAKING_CHANGE"] | None = None
        if not result.converged:
            hitl_stage = "DEBATE_DEADLOCK"
        elif result.requires_breaking_change_hitl:
            hitl_stage = "BREAKING_CHANGE"

        status: Literal["SPEC_APPROVED", "DEBATING"] = (
            "SPEC_APPROVED"
            if (result.converged and not result.requires_breaking_change_hitl)
            else "DEBATING"
        )

        return {
            "deliberation_result": result.model_dump(),
            "implementation_spec": (
                result.implementation_spec.model_dump() if result.implementation_spec else None
            ),
            "test_plan": result.test_plan.model_dump() if result.test_plan else None,
            "design_audit_verdict": (
                result.audit_verdict.model_dump() if result.audit_verdict else None
            ),
            "current_rank": next_rank,
            "hitl_stage": hitl_stage,
            "session_annotations": annotations,
            "status": status,
        }

    def provision_sandbox(state: BatutaWorkflowState) -> dict[str, Any]:
        _check_preemption(state, "provision_sandbox")
        sandbox_id, ws_path = _provision_fresh_sandbox(state)
        return {
            "sandbox_id": sandbox_id,
            "workspace_path": ws_path,
            "status": "SANDBOX_READY",
        }

    def run_implementer(state: BatutaWorkflowState) -> dict[str, Any]:
        was_preempted = _check_preemption(state, "run_implementer")
        task = state["task"]
        sandbox_id = state.get("sandbox_id")
        ws_path = state.get("workspace_path")
        if (
            was_preempted
            or sandbox_id is None
            or sandbox_id not in deps.sandbox_manager._active_sessions
        ):
            sandbox_id, ws_path = _provision_fresh_sandbox(state)

        patch_result = deps.coding_harness.execute_patch(
            ticket_id=task["ticket_id"],
            title=task["title"],
            description=task["description"],
            target_files=task["target_files"],
            current_rank=state["current_rank"],
            attempt_number=state["attempt_number"],
            sandbox_manager=deps.sandbox_manager,
            session_id=sandbox_id,
            model_registry=deps.model_registry,
            proxy=deps.proxy,
            hydrated_context=state.get("hydrated_context"),
            failure_diagnostics=state.get("failure_diagnostics") or None,
            escalated_from_rank=state.get("escalated_from_rank"),
            implementation_spec=state.get("implementation_spec"),
            test_plan=state.get("test_plan"),
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in patch_result.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="IMPLEMENT",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        return {
            "sandbox_id": sandbox_id,
            "workspace_path": ws_path,
            "patch_result": patch_result.model_dump(),
            "session_annotations": annotations,
            "status": "IMPLEMENTING",
        }

    def run_verification(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        sandbox_id = state["sandbox_id"]
        assert sandbox_id is not None

        report = deps.gate_runner.run_in_sandbox(
            ticket_id=task["ticket_id"],
            attempt_number=state["attempt_number"],
            current_rank=state["current_rank"],
            task=task,
            sandbox_manager=deps.sandbox_manager,
            session_id=sandbox_id,
            model_registry=deps.model_registry,
            test_plan=state.get("test_plan"),
        )
        report_dict = report.model_dump()
        next_route = route_after_verification(
            {**state, "verification_report": report_dict},
            max_configured_rank=deps.model_registry.max_rank,
        )
        hitl_stage = "VERIFICATION" if next_route == "hitl_escalation" else None
        return {
            "verification_report": report_dict,
            "hitl_stage": hitl_stage,
            "status": "VERIFYING",
        }

    def retry_same_rank(state: BatutaWorkflowState) -> dict[str, Any]:
        update = apply_retry_transition(
            state, step_up=False, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = None
        return update

    def step_up_next_rank(state: BatutaWorkflowState) -> dict[str, Any]:
        prev_rank = state["current_rank"]
        update = apply_retry_transition(
            state, step_up=True, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = prev_rank
        return update

    def run_peer_review(
        state: BatutaWorkflowState,
    ) -> Command[
        Literal["publish_draft_pr", "peer_review_rework", "hitl_escalation", "provision_sandbox"]
    ]:
        was_preempted = _check_preemption(state, "run_peer_review")
        if was_preempted:
            # Container was destroyed during preemption; re-provision & re-apply approved spec
            return Command(
                goto="provision_sandbox",
                update={"sandbox_id": None, "status": "SPEC_APPROVED"},
            )

        task = state["task"]
        spec_dict = state.get("implementation_spec")
        tp_dict = state.get("test_plan")
        assert spec_dict is not None and tp_dict is not None
        spec = ImplementationSpec(**spec_dict)
        test_plan = TestPlan(**tp_dict)

        review = reviewer.review_patch(
            ticket_id=task["ticket_id"],
            workspace_path=state.get("workspace_path") or ".",
            spec=spec,
            test_plan=test_plan,
            patch_result=state.get("patch_result") or {},
            verification_report=state.get("verification_report") or {},
            hydrated_context=state.get("hydrated_context"),
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in review.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="CODE_REVIEW",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        rejections = state.get("peer_review_rejections", 0) + (0 if review.approved else 1)
        review_dict = review.model_dump()
        next_target = route_after_peer_review(
            {
                **state,
                "peer_review_result": review_dict,
                "peer_review_rejections": rejections,
            }
        )
        ws_path = state.get("workspace_path") or "."
        latest_diff = DiffSpecValidator.extract_workspace_diff(
            ws_path, max_chars=24000
        ) or state.get("latest_git_diff")
        return Command(
            goto=next_target,
            update={
                "peer_review_result": review_dict,
                "peer_review_rejections": rejections,
                "hitl_stage": None if review.approved else "PEER_REVIEW",
                "session_annotations": annotations,
                "latest_git_diff": latest_diff,
                "status": "PEER_APPROVED" if review.approved else "CODE_REVIEW",
            },
        )

    def peer_review_rework(state: BatutaWorkflowState) -> dict[str, Any]:
        review = state.get("peer_review_result") or {}
        next_attempt = state["attempt_number"] + 1
        prev_rank = state["current_rank"]
        next_rank = (
            min(prev_rank + 1, deps.model_registry.max_rank)
            if prev_rank < deps.model_registry.max_rank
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

    def publish_draft_pr(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        patch_result = state.get("patch_result") or {}
        routing = ModelBindingMetadata(**patch_result["model_routing"])
        workspace_path = state.get("workspace_path") or "."

        pr_url = deps.pr_publisher.publish(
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
            dry_run=deps.dry_run_vcs,
        )
        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]

        return {
            "pr_url": pr_url,
            "status": "PR_CREATED",
        }

    def hitl_escalation(
        state: BatutaWorkflowState,
    ) -> Command[Literal["run_deliberation", "provision_sandbox", "run_retrospective"]]:
        task = state["task"]
        stage = state.get("hitl_stage")
        report = state.get("verification_report") or {}
        gate_results = report.get("gate_results") or []
        gitleaks_failed = any(
            g.get("gate_name") == "GITLEAKS_SECRETS" and not g.get("passed", True)
            for g in gate_results
        )

        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]

        delib = state.get("deliberation_result") or {}
        spec = state.get("implementation_spec") or {}
        review = state.get("peer_review_result") or {}
        patch_result = state.get("patch_result") or {}
        mod_files = patch_result.get("modified_files") or []

        if stage == "DEBATE_DEADLOCK":
            risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = "HIGH"
            trigger_reason = (
                delib.get("deadlock_reason")
                or "Deliberation reached 6-turn limit without unanimous 3-way sign-off."
            )
            security_summary = (state.get("design_audit_verdict") or {}).get(
                "veto_reason"
            ) or "Design consensus not reached."
        elif stage == "BREAKING_CHANGE":
            risk_level = "HIGH"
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
            risk_level = "HIGH"
            trigger_reason = (
                f"Verification failed after {state['attempt_number']} attempts "
                f"(rank={state['current_rank']})."
            )
            diags = report.get("actionable_fix_diagnostics") or []
            security_summary = "; ".join(diags) if diags else "No diagnostics."

        arch_summary = spec.get("architectural_summary") or (
            f"Target files: {', '.join(task['target_files'])}"
        )
        payload = InterruptReviewPayload(
            thread_id=state["thread_id"],
            ticket_id=task["ticket_id"],
            trigger_reason=trigger_reason,
            risk_level=risk_level,
            architectural_summary=arch_summary,
            security_verdict_summary=security_summary,
            diff_stat_summary=f"Modified {len(mod_files)} file(s): {', '.join(mod_files)}",
        )

        raw_decision = interrupt(payload.model_dump())
        decision = HumanApprovalDecision(**raw_decision)

        if decision.decision == "ABORT":
            return Command(
                goto="run_retrospective",
                update={
                    "hitl_decision": decision.model_dump(),
                    "status": "FAILED",
                },
            )

        if stage == "BREAKING_CHANGE" and decision.decision == "APPROVE":
            return Command(
                goto="provision_sandbox",
                update={
                    "hitl_decision": decision.model_dump(),
                    "hitl_stage": None,
                    "status": "SPEC_APPROVED",
                },
            )

        if stage == "DEBATE_DEADLOCK" and decision.decision == "REVISE":
            return Command(
                goto="run_deliberation",
                update={
                    "hitl_decision": decision.model_dump(),
                    "human_debate_guidance": decision.revision_instructions,
                    "hitl_stage": None,
                    "status": "DEBATING",
                },
            )

        if (
            stage in ("VERIFICATION", "PEER_REVIEW")
            and decision.decision == "REVISE"
            and not gitleaks_failed
        ):
            new_diags = list(state.get("failure_diagnostics") or [])
            if decision.revision_instructions:
                new_diags.append(f"[HITL_REVISION]: {decision.revision_instructions}")
            return Command(
                goto="provision_sandbox",
                update={
                    "hitl_decision": decision.model_dump(),
                    "failure_diagnostics": new_diags,
                    "attempt_number": 1,
                    "peer_review_rejections": 0,
                    "hitl_stage": None,
                    "status": "IMPLEMENTING",
                },
            )

        return Command(
            goto="run_retrospective",
            update={
                "hitl_decision": decision.model_dump(),
                "status": "ESCALATED_HITL",
            },
        )

    def run_retrospective(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        delib = state.get("deliberation_result") or {}
        patch_result = state.get("patch_result") or {}
        report = state.get("verification_report") or {}
        review = state.get("peer_review_result") or {}
        hydrated = state.get("hydrated_context") or {}

        insights: list[CandidateInsight] = []
        for source in (delib, patch_result, report, review):
            for item in source.get("discovered_insights") or []:
                insights.append(CandidateInsight(**item))

        invalidated_ids = list(
            dict.fromkeys(
                [
                    *(delib.get("invalidated_knowledge_ids") or []),
                    *(patch_result.get("invalidated_knowledge_ids") or []),
                    *(report.get("invalidated_knowledge_ids") or []),
                    *(review.get("invalidated_knowledge_ids") or []),
                ]
            )
        )
        validated_ids: list[str] = []
        if state.get("pr_url"):
            for bucket in ("active", "suspect"):
                for entry in hydrated.get(bucket) or []:
                    eid = entry.get("entry_id")
                    if eid and eid not in invalidated_ids:
                        validated_ids.append(eid)

        deps.knowledge_store.record_file_touch(
            touched_files=task["target_files"],
            referenced_entry_ids=validated_ids,
        )

        failure_diags: list[str] = []
        if report and not report.get("overall_passed"):
            failure_diags = list(report.get("actionable_fix_diagnostics") or [])

        repo_candidate = state.get("workspace_path") or task.get("repo_url")
        retro_report = curator_agent.curate_post_run(
            ticket_id=ticket_id,
            repo_path=repo_candidate,
            target_files=task["target_files"],
            candidate_insights=insights,
            invalidated_entry_ids=invalidated_ids,
            validated_entry_ids=validated_ids,
            failure_diagnostics=failure_diags or None,
            session_annotations=state.get("session_annotations") or [],
            persist=deps.persist_knowledge,
        )

        final_status = (
            state["status"]
            if state["status"] in ("ESCALATED_HITL", "FAILED")
            else "RETROSPECTIVE_COMPLETE"
        )
        return {
            "retrospective_report": retro_report.model_dump(),
            "status": final_status,
        }

    def _route_verification_p3(
        state: BatutaWorkflowState,
    ) -> Literal["run_peer_review", "hitl_escalation", "retry_same_rank", "step_up_next_rank"]:
        route = route_after_verification(state, max_configured_rank=deps.model_registry.max_rank)
        if route == "publish_draft_pr":
            return "run_peer_review"
        return route

    builder = StateGraph(BatutaWorkflowState)
    builder.add_node("ingest_task", ingest_task)
    builder.add_node("hydrate_context", hydrate_context)
    builder.add_node("triage_governance_gate", triage_governance_gate)
    builder.add_node("run_deliberation", run_deliberation)
    builder.add_node("provision_sandbox", provision_sandbox)
    builder.add_node("run_implementer", run_implementer)
    builder.add_node("run_verification", run_verification)
    builder.add_node("retry_same_rank", retry_same_rank)
    builder.add_node("step_up_next_rank", step_up_next_rank)
    builder.add_node("run_peer_review", run_peer_review)
    builder.add_node("peer_review_rework", peer_review_rework)
    builder.add_node("publish_draft_pr", publish_draft_pr)
    builder.add_node("hitl_escalation", hitl_escalation)
    builder.add_node("run_retrospective", run_retrospective)

    builder.add_edge(START, "ingest_task")
    builder.add_edge("ingest_task", "hydrate_context")
    builder.add_edge("hydrate_context", "triage_governance_gate")
    builder.add_conditional_edges(
        "run_deliberation",
        route_after_deliberation,
        {
            "provision_sandbox": "provision_sandbox",
            "hitl_escalation": "hitl_escalation",
        },
    )
    builder.add_edge("provision_sandbox", "run_implementer")
    builder.add_edge("run_implementer", "run_verification")
    builder.add_conditional_edges(
        "run_verification",
        _route_verification_p3,
        {
            "run_peer_review": "run_peer_review",
            "hitl_escalation": "hitl_escalation",
            "retry_same_rank": "retry_same_rank",
            "step_up_next_rank": "step_up_next_rank",
        },
    )
    builder.add_edge("retry_same_rank", "run_implementer")
    builder.add_edge("step_up_next_rank", "run_implementer")
    builder.add_edge("peer_review_rework", "run_implementer")
    builder.add_edge("publish_draft_pr", "run_retrospective")
    builder.add_edge("run_retrospective", END)

    return builder.compile(checkpointer=checkpointer)


def build_phase4_graph(
    deps: WorkflowDependencies,
    checkpointer: Any | None = None,
) -> Any:
    """Compiles the Phase 4 enterprise-governed LangGraph pipeline with telemetry, breakers & audit."""
    orchestrator = deps.deliberation_orchestrator or BatutaGroupChatOrchestrator(
        deps.model_registry, dry_run=deps.sandbox_manager.dry_run
    )
    reviewer = deps.peer_reviewer or PostImplementationPeerReviewer(
        deps.model_registry, dry_run=deps.sandbox_manager.dry_run
    )
    curator_agent = deps.curator_agent or RetrospectiveCuratorAgent(
        deps.knowledge_store,
        model_registry=deps.model_registry,
        dry_run=deps.sandbox_manager.dry_run,
    )
    telemetry_store = deps.telemetry_store
    circuit_breaker = deps.circuit_breaker
    governance_policy = deps.governance_policy or GovernancePolicyEngine()
    audit_log = deps.audit_log
    notifier = deps.notifier

    if telemetry_store is not None or circuit_breaker is not None:
        deps.model_registry.attach_telemetry(telemetry_store, circuit_breaker)

    def _record_node_span(
        state: BatutaWorkflowState,
        *,
        phase: str,
        agent_role: str,
        status: Literal["OK", "ERROR", "CIRCUIT_TRIPPED", "HITL_PAUSED"] = "OK",
        error_message: str | None = None,
    ) -> None:
        if telemetry_store is None:
            return
        now = datetime.now(UTC).isoformat()
        telemetry_store.record_span(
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

    def _trip_breaker(
        state: BatutaWorkflowState, exc: CircuitBreakerTrippedError, phase: str
    ) -> Command[Literal["hitl_escalation"]]:
        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]
        _record_node_span(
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
                "status": "CIRCUIT_BREAKER_TRIPPED",
                "hitl_stage": "CIRCUIT_BREAKER",
                "circuit_breaker_error": str(exc),
            },
        )

    def _provision_fresh_sandbox(state: BatutaWorkflowState) -> tuple[str, str]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        branch_name = state["branch_name"]
        if deps.sandbox_manager.dry_run:
            ws_path = tempfile.mkdtemp(prefix=f"batuta-dryrun-{ticket_id}-")
            ephemeral = True
        else:
            ws_path = deps.sandbox_manager.prepare_workspace(
                repo_url=task["repo_url"],
                base_branch=task.get("base_branch", "main"),
                branch_name=branch_name,
                ticket_id=ticket_id,
            )
            ephemeral = True

        socket_dir = str(deps.proxy.socket_dir) if deps.proxy and deps.proxy.socket_dir else None
        session = deps.sandbox_manager.provision(
            ticket_id=ticket_id,
            workspace_path=ws_path,
            branch_name=branch_name,
            driver=deps.driver_override,
            proxy_socket_dir=socket_dir,
            ephemeral_workspace=ephemeral,
        )
        return session.sandbox_id, session.workspace_path

    def _check_preemption(state: BatutaWorkflowState, paused_before_node: str) -> bool:
        if (
            state.get("track") == "TRACK_B_BUG"
            and deps.preemption_coordinator is not None
            and deps.preemption_coordinator.should_preempt_track_b()
        ):
            if state.get("sandbox_id"):
                deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]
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

    def ingest_task(state: BatutaWorkflowState) -> dict[str, Any]:
        task_obj = Phase1TaskInput(**state["task"])
        if not task_obj.target_files and Path(task_obj.repo_url).exists():
            task_obj.target_files = discover_relevant_files(
                task_obj.repo_url, f"{task_obj.title}\n{task_obj.description}"
            )
        if circuit_breaker is not None:
            circuit_breaker.start_ticket_timer(task_obj.ticket_id)
        pre_triggers = governance_policy.evaluate_pre_flight_targets(task_obj.target_files)
        requires_triage = bool(state.get("requires_triage_hitl") or pre_triggers)
        triage_approved = bool(state.get("triage_approved", not requires_triage))
        return {
            "task": task_obj.model_dump(),
            "thread_id": state.get("thread_id") or f"batuta-{task_obj.ticket_id}",
            "branch_name": state.get("branch_name") or f"batuta/{task_obj.ticket_id}",
            "current_rank": task_obj.initial_rank,
            "attempt_number": 1,
            "failure_diagnostics": [],
            "session_annotations": list(state.get("session_annotations") or []),
            "escalated_from_rank": None,
            "peer_review_rejections": 0,
            "hitl_stage": None,
            "preempted_at_node": None,
            "requires_triage_hitl": requires_triage,
            "triage_approved": triage_approved,
            "policy_gate_approved": bool(state.get("policy_gate_approved", False)),
            "circuit_breaker_error": None,
            "attestation_records": list(state.get("attestation_records") or []),
            "status": "INGESTED",
        }

    def hydrate_context(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        target_files = task["target_files"]
        repo_url = task["repo_url"]

        blob_shas: dict[str, str] = {}
        ast_hashes: dict[str, str] = {}
        if Path(repo_url).exists():
            blob_shas = deps.knowledge_store.compute_git_blob_shas(repo_url, target_files)
            ast_hashes = deps.knowledge_store.compute_ast_symbol_hashes(repo_url, target_files)

        hydrated = deps.knowledge_store.hydrate_for_files(
            target_files,
            current_blob_shas=blob_shas or None,
            current_ast_hashes=ast_hashes or None,
        )
        quirks = deps.knowledge_store.load_quirks_markdown()

        if telemetry_store is not None and hydrated["active"]:
            telemetry_store.record_hydration_savings(
                ticket_id=task["ticket_id"],
                thread_id=state["thread_id"],
                active_entries_count=len(hydrated["active"]),
            )

        annotations = list(state.get("session_annotations") or [])
        suspect_ids = [e.entry_id for e in hydrated["suspect"]]
        if suspect_ids:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="HYDRATE",
                    attempt=state["attempt_number"],
                    message=(
                        f"Flagged SUSPECT knowledge entries on hydration: {', '.join(suspect_ids)}"
                    ),
                    target_files=target_files,
                    suspect_entry_ids=suspect_ids,
                )
            )

        return {
            "hydrated_context": {
                "active": [e.model_dump() for e in hydrated["active"]],
                "suspect": [e.model_dump() for e in hydrated["suspect"]],
                "quirks_markdown": quirks,
            },
            "session_annotations": annotations,
            "status": "CONTEXT_HYDRATED",
        }

    def triage_governance_gate(
        state: BatutaWorkflowState,
    ) -> Command[Literal["run_deliberation", "run_retrospective"]]:
        if state.get("requires_triage_hitl") is True and not state.get("triage_approved"):
            task = state["task"]
            triggers = governance_policy.evaluate_pre_flight_targets(task["target_files"])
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
            if notifier is not None:
                notifier.notify_interrupt(payload.model_dump())
            _record_node_span(
                state, phase="TRIAGE", agent_role="governance_gate", status="HITL_PAUSED"
            )

            raw_decision = interrupt(payload.model_dump())
            decision = HumanApprovalDecision(**raw_decision)
            attestations = list(state.get("attestation_records") or [])
            if audit_log is not None:
                rec = audit_log.record_decision(
                    thread_id=state["thread_id"],
                    ticket_id=task["ticket_id"],
                    hitl_stage="TRIAGE_GOVERNANCE",
                    decision=decision.decision,
                    reviewer_identity=decision.reviewer_identity,
                    revision_instructions=decision.revision_instructions,
                )
                attestations.append(rec.model_dump())

            if decision.decision == "ABORT":
                return Command(
                    goto="run_retrospective",
                    update={
                        "hitl_decision": decision.model_dump(),
                        "hitl_stage": "TRIAGE_GOVERNANCE",
                        "attestation_records": attestations,
                        "status": "FAILED",
                    },
                )
            return Command(
                goto="run_deliberation",
                update={
                    "hitl_decision": decision.model_dump(),
                    "triage_approved": True,
                    "hitl_stage": None,
                    "attestation_records": attestations,
                },
            )
        return Command(goto="run_deliberation")

    def run_deliberation(
        state: BatutaWorkflowState,
    ) -> Command[Literal["provision_sandbox", "hitl_escalation"]]:
        _check_preemption(state, "run_deliberation")
        task = state["task"]
        try:
            if circuit_breaker is not None:
                circuit_breaker.check_before_step(task["ticket_id"])
            with active_telemetry_context(
                ticket_id=task["ticket_id"], thread_id=state["thread_id"], phase="DEBATE"
            ):
                repo_path = task["repo_url"] if Path(task["repo_url"]).exists() else None
                result = orchestrator.run_debate(
                    ticket_id=task["ticket_id"],
                    title=task["title"],
                    description=task["description"],
                    target_files=task["target_files"],
                    repo_path=repo_path,
                    hydrated_context=state.get("hydrated_context"),
                    human_revision_notes=state.get("human_debate_guidance"),
                )
        except CircuitBreakerTrippedError as exc:
            return _trip_breaker(state, exc, "DEBATE")

        _record_node_span(
            state,
            phase="DEBATE",
            agent_role="deliberation_group_chat",
            status="OK" if result.converged else "HITL_PAUSED",
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in result.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="DEBATE",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        next_rank = state["current_rank"]
        if result.implementation_spec is not None:
            next_rank = min(
                max(state["current_rank"], result.implementation_spec.implementer_min_rank),
                deps.model_registry.max_rank,
            )

        hitl_stage: Literal["DEBATE_DEADLOCK", "BREAKING_CHANGE"] | None = None
        if not result.converged:
            hitl_stage = "DEBATE_DEADLOCK"
        elif result.requires_breaking_change_hitl:
            hitl_stage = "BREAKING_CHANGE"

        delib_dict = result.model_dump()
        next_target = route_after_deliberation({**state, "deliberation_result": delib_dict})
        return Command(
            goto=next_target,
            update={
                "deliberation_result": delib_dict,
                "implementation_spec": (
                    result.implementation_spec.model_dump() if result.implementation_spec else None
                ),
                "test_plan": result.test_plan.model_dump() if result.test_plan else None,
                "design_audit_verdict": (
                    result.audit_verdict.model_dump() if result.audit_verdict else None
                ),
                "current_rank": next_rank,
                "hitl_stage": hitl_stage,
                "session_annotations": annotations,
                "status": "SPEC_APPROVED" if next_target == "provision_sandbox" else "DEBATING",
            },
        )

    def provision_sandbox(state: BatutaWorkflowState) -> dict[str, Any]:
        _check_preemption(state, "provision_sandbox")
        sandbox_id, ws_path = _provision_fresh_sandbox(state)
        return {
            "sandbox_id": sandbox_id,
            "workspace_path": ws_path,
            "status": "SANDBOX_READY",
        }

    def run_implementer(
        state: BatutaWorkflowState,
    ) -> Command[Literal["run_verification", "hitl_escalation"]]:
        was_preempted = _check_preemption(state, "run_implementer")
        task = state["task"]
        sandbox_id = state.get("sandbox_id")
        ws_path = state.get("workspace_path")
        if (
            was_preempted
            or sandbox_id is None
            or sandbox_id not in deps.sandbox_manager._active_sessions
        ):
            sandbox_id, ws_path = _provision_fresh_sandbox(state)

        try:
            if circuit_breaker is not None:
                circuit_breaker.check_before_step(task["ticket_id"])
            with active_telemetry_context(
                ticket_id=task["ticket_id"], thread_id=state["thread_id"], phase="IMPLEMENT"
            ):
                patch_result = deps.coding_harness.execute_patch(
                    ticket_id=task["ticket_id"],
                    title=task["title"],
                    description=task["description"],
                    target_files=task["target_files"],
                    current_rank=state["current_rank"],
                    attempt_number=state["attempt_number"],
                    sandbox_manager=deps.sandbox_manager,
                    session_id=sandbox_id,
                    model_registry=deps.model_registry,
                    proxy=deps.proxy,
                    hydrated_context=state.get("hydrated_context"),
                    failure_diagnostics=state.get("failure_diagnostics") or None,
                    escalated_from_rank=state.get("escalated_from_rank"),
                    implementation_spec=state.get("implementation_spec"),
                    test_plan=state.get("test_plan"),
                )
        except CircuitBreakerTrippedError as exc:
            return _trip_breaker({**state, "sandbox_id": sandbox_id}, exc, "IMPLEMENT")

        annotations = list(state.get("session_annotations") or [])
        for insight in patch_result.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="IMPLEMENT",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )
        return Command(
            goto="run_verification",
            update={
                "sandbox_id": sandbox_id,
                "workspace_path": ws_path,
                "patch_result": patch_result.model_dump(),
                "session_annotations": annotations,
                "status": "IMPLEMENTING",
            },
        )

    def run_verification(
        state: BatutaWorkflowState,
    ) -> Command[
        Literal["run_peer_review", "retry_same_rank", "step_up_next_rank", "hitl_escalation"]
    ]:
        task = state["task"]
        sandbox_id = state["sandbox_id"]
        assert sandbox_id is not None

        try:
            if circuit_breaker is not None:
                circuit_breaker.check_before_step(task["ticket_id"])
            with active_telemetry_context(
                ticket_id=task["ticket_id"], thread_id=state["thread_id"], phase="VERIFY"
            ):
                report = deps.gate_runner.run_in_sandbox(
                    ticket_id=task["ticket_id"],
                    attempt_number=state["attempt_number"],
                    current_rank=state["current_rank"],
                    task=task,
                    sandbox_manager=deps.sandbox_manager,
                    session_id=sandbox_id,
                    model_registry=deps.model_registry,
                    test_plan=state.get("test_plan"),
                )
        except CircuitBreakerTrippedError as exc:
            return _trip_breaker(state, exc, "VERIFY")

        _record_node_span(
            state,
            phase="VERIFY",
            agent_role="verification_runner",
            status="OK" if report.overall_passed else "ERROR",
        )

        report_dict = report.model_dump()
        route = route_after_verification(
            {**state, "verification_report": report_dict},
            max_configured_rank=deps.model_registry.max_rank,
        )
        next_target: Literal[
            "run_peer_review", "retry_same_rank", "step_up_next_rank", "hitl_escalation"
        ] = "run_peer_review" if route == "publish_draft_pr" else route
        hitl_stage = "VERIFICATION" if next_target == "hitl_escalation" else None
        return Command(
            goto=next_target,
            update={
                "verification_report": report_dict,
                "hitl_stage": hitl_stage,
                "status": "VERIFYING",
            },
        )

    def retry_same_rank(state: BatutaWorkflowState) -> dict[str, Any]:
        update = apply_retry_transition(
            state, step_up=False, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = None
        return update

    def step_up_next_rank(state: BatutaWorkflowState) -> dict[str, Any]:
        prev_rank = state["current_rank"]
        update = apply_retry_transition(
            state, step_up=True, max_configured_rank=deps.model_registry.max_rank
        )
        update["escalated_from_rank"] = prev_rank
        return update

    def run_peer_review(
        state: BatutaWorkflowState,
    ) -> Command[
        Literal[
            "post_patch_policy_gate", "peer_review_rework", "hitl_escalation", "provision_sandbox"
        ]
    ]:
        was_preempted = _check_preemption(state, "run_peer_review")
        if was_preempted:
            return Command(
                goto="provision_sandbox",
                update={"sandbox_id": None, "status": "SPEC_APPROVED"},
            )

        task = state["task"]
        spec_dict = state.get("implementation_spec")
        tp_dict = state.get("test_plan")
        assert spec_dict is not None and tp_dict is not None
        spec = ImplementationSpec(**spec_dict)
        test_plan = TestPlan(**tp_dict)

        try:
            if circuit_breaker is not None:
                circuit_breaker.check_before_step(task["ticket_id"])
            with active_telemetry_context(
                ticket_id=task["ticket_id"], thread_id=state["thread_id"], phase="CODE_REVIEW"
            ):
                review = reviewer.review_patch(
                    ticket_id=task["ticket_id"],
                    workspace_path=state.get("workspace_path") or ".",
                    spec=spec,
                    test_plan=test_plan,
                    patch_result=state.get("patch_result") or {},
                    verification_report=state.get("verification_report") or {},
                    hydrated_context=state.get("hydrated_context"),
                )
        except CircuitBreakerTrippedError as exc:
            return _trip_breaker(state, exc, "CODE_REVIEW")

        _record_node_span(
            state,
            phase="CODE_REVIEW",
            agent_role="peer_reviewer",
            status="OK" if review.approved else "ERROR",
        )

        annotations = list(state.get("session_annotations") or [])
        for insight in review.discovered_insights:
            annotations.append(
                deps.knowledge_store.record_annotation(
                    phase="CODE_REVIEW",
                    attempt=state["attempt_number"],
                    message=insight.summary,
                    target_files=insight.target_files,
                )
            )

        rejections = state.get("peer_review_rejections", 0) + (0 if review.approved else 1)
        review_dict = review.model_dump()
        route = route_after_peer_review(
            {
                **state,
                "peer_review_result": review_dict,
                "peer_review_rejections": rejections,
            }
        )
        next_target: Literal["post_patch_policy_gate", "peer_review_rework", "hitl_escalation"] = (
            "post_patch_policy_gate" if route == "publish_draft_pr" else route
        )
        ws_path = state.get("workspace_path") or "."
        latest_diff = DiffSpecValidator.extract_workspace_diff(
            ws_path, max_chars=24000
        ) or state.get("latest_git_diff")
        return Command(
            goto=next_target,
            update={
                "peer_review_result": review_dict,
                "peer_review_rejections": rejections,
                "hitl_stage": None if review.approved else "PEER_REVIEW",
                "session_annotations": annotations,
                "latest_git_diff": latest_diff,
                "status": "PEER_APPROVED" if review.approved else "CODE_REVIEW",
            },
        )

    def peer_review_rework(state: BatutaWorkflowState) -> dict[str, Any]:
        review = state.get("peer_review_result") or {}
        next_attempt = state["attempt_number"] + 1
        prev_rank = state["current_rank"]
        next_rank = (
            min(prev_rank + 1, deps.model_registry.max_rank)
            if prev_rank < deps.model_registry.max_rank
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
        state: BatutaWorkflowState,
    ) -> Command[Literal["publish_draft_pr", "hitl_escalation"]]:
        if state.get("policy_gate_approved") is True:
            return Command(goto="publish_draft_pr")

        patch_result = state.get("patch_result") or {}
        mod_files = list(patch_result.get("modified_files") or [])
        ws_path = state.get("workspace_path") or "."
        git_diff = (
            DiffSpecValidator.extract_workspace_diff(ws_path, max_chars=24000)
            or state.get("latest_git_diff")
            or ""
        )
        triggers = governance_policy.evaluate_post_patch_diff(mod_files, git_diff)
        if triggers:
            return Command(
                goto="hitl_escalation",
                update={
                    "hitl_stage": "POST_PATCH_POLICY",
                    "failure_diagnostics": triggers,
                    "latest_git_diff": git_diff,
                },
            )
        return Command(goto="publish_draft_pr", update={"latest_git_diff": git_diff})

    def publish_draft_pr(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        patch_result = state.get("patch_result") or {}
        routing = ModelBindingMetadata(**patch_result["model_routing"])
        workspace_path = state.get("workspace_path") or "."

        pr_url = deps.pr_publisher.publish(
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
            dry_run=deps.dry_run_vcs,
        )
        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(state["sandbox_id"])  # type: ignore[arg-type]

        return {
            "pr_url": pr_url,
            "status": "PR_CREATED",
        }

    def hitl_escalation(
        state: BatutaWorkflowState,
    ) -> Command[
        Literal["run_deliberation", "provision_sandbox", "publish_draft_pr", "run_retrospective"]
    ]:
        task = state["task"]
        stage = state.get("hitl_stage") or "VERIFICATION"
        report = state.get("verification_report") or {}
        gate_results = report.get("gate_results") or []
        gitleaks_failed = any(
            g.get("gate_name") == "GITLEAKS_SECRETS" and not g.get("passed", True)
            for g in gate_results
        )

        ws_path = state.get("workspace_path") or "."
        diff_text = (
            (DiffSpecValidator.extract_workspace_diff(ws_path, max_chars=24000) if ws_path else "")
            or state.get("latest_git_diff")
            or ""
        )
        diff_sha256 = hashlib.sha256(diff_text.encode("utf-8")).hexdigest() if diff_text else ""

        # Preserve workspace directory for POST_PATCH_POLICY so APPROVE can still publish_draft_pr
        if state.get("sandbox_id"):
            deps.sandbox_manager.destroy(
                state["sandbox_id"],  # type: ignore[arg-type]
                cleanup_workspace=(stage != "POST_PATCH_POLICY"),
            )

        delib = state.get("deliberation_result") or {}
        spec = state.get("implementation_spec") or {}
        review = state.get("peer_review_result") or {}
        patch_result = state.get("patch_result") or {}
        mod_files = patch_result.get("modified_files") or []

        if stage == "CIRCUIT_BREAKER":
            risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = "HIGH"
            trigger_reason = (
                state.get("circuit_breaker_error")
                or "Ticket circuit breaker tripped (token/cost/wall-time budget exceeded)."
            )
            security_summary = trigger_reason
        elif stage == "POST_PATCH_POLICY":
            risk_level = "HIGH"
            triggers = state.get("failure_diagnostics") or []
            trigger_reason = (
                "; ".join(triggers)
                if triggers
                else "High-impact post-patch diff requires explicit human approval."
            )
            security_summary = "Post-patch schema/dependency/security policy gate triggered."
        elif stage == "DEBATE_DEADLOCK":
            risk_level = "HIGH"
            trigger_reason = (
                delib.get("deadlock_reason")
                or "Deliberation reached 6-turn limit without unanimous 3-way sign-off."
            )
            security_summary = (state.get("design_audit_verdict") or {}).get(
                "veto_reason"
            ) or "Design consensus not reached."
        elif stage == "BREAKING_CHANGE":
            risk_level = "HIGH"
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
            risk_level = "HIGH"
            trigger_reason = (
                f"Verification failed after {state['attempt_number']} attempts "
                f"(rank={state['current_rank']})."
            )
            diags = report.get("actionable_fix_diagnostics") or []
            security_summary = "; ".join(diags) if diags else "No diagnostics."

        arch_summary = spec.get("architectural_summary") or (
            f"Target files: {', '.join(task['target_files'])}"
        )
        payload = InterruptReviewPayload(
            thread_id=state["thread_id"],
            ticket_id=task["ticket_id"],
            trigger_reason=trigger_reason,
            risk_level=risk_level,
            architectural_summary=arch_summary,
            security_verdict_summary=security_summary,
            diff_stat_summary=f"Modified {len(mod_files)} file(s): {', '.join(mod_files)}",
        )
        if notifier is not None:
            notifier.notify_interrupt(payload.model_dump())

        raw_decision = interrupt(payload.model_dump())
        decision = HumanApprovalDecision(**raw_decision)

        attestations = list(state.get("attestation_records") or [])
        if audit_log is not None:
            rec = audit_log.record_decision(
                thread_id=state["thread_id"],
                ticket_id=task["ticket_id"],
                hitl_stage=stage,
                decision=decision.decision,
                reviewer_identity=decision.reviewer_identity,
                revision_instructions=decision.revision_instructions,
                diff_sha256=diff_sha256,
            )
            attestations.append(rec.model_dump())

        if decision.decision == "ABORT":
            return Command(
                goto="run_retrospective",
                update={
                    "hitl_decision": decision.model_dump(),
                    "attestation_records": attestations,
                    "status": "FAILED",
                },
            )

        if stage == "BREAKING_CHANGE" and decision.decision == "APPROVE":
            return Command(
                goto="provision_sandbox",
                update={
                    "hitl_decision": decision.model_dump(),
                    "attestation_records": attestations,
                    "hitl_stage": None,
                    "status": "SPEC_APPROVED",
                },
            )

        if stage == "POST_PATCH_POLICY" and decision.decision == "APPROVE":
            # Verification & peer review ALREADY passed before POST_PATCH_POLICY
            return Command(
                goto="publish_draft_pr",
                update={
                    "hitl_decision": decision.model_dump(),
                    "attestation_records": attestations,
                    "policy_gate_approved": True,
                    "hitl_stage": None,
                    "status": "PEER_APPROVED",
                },
            )

        if stage == "DEBATE_DEADLOCK" and decision.decision == "REVISE":
            return Command(
                goto="run_deliberation",
                update={
                    "hitl_decision": decision.model_dump(),
                    "attestation_records": attestations,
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
            if circuit_breaker is not None:
                circuit_breaker.start_ticket_timer(task["ticket_id"], reset=True)
            new_diags = list(state.get("failure_diagnostics") or [])
            if decision.revision_instructions:
                new_diags.append(f"[HITL_REVISION]: {decision.revision_instructions}")
            return Command(
                goto="provision_sandbox",
                update={
                    "hitl_decision": decision.model_dump(),
                    "attestation_records": attestations,
                    "failure_diagnostics": new_diags,
                    "attempt_number": 1,
                    "peer_review_rejections": 0,
                    "hitl_stage": None,
                    "circuit_breaker_error": None,
                    "status": "IMPLEMENTING",
                },
            )

        # Immutable Safety Gate: APPROVE on VERIFICATION / PEER_REVIEW / CIRCUIT_BREAKER
        # NEVER bypasses failed gates or pushes a PR; routes cleanly to retrospective.
        return Command(
            goto="run_retrospective",
            update={
                "hitl_decision": decision.model_dump(),
                "attestation_records": attestations,
                "status": "ESCALATED_HITL",
            },
        )

    def run_retrospective(state: BatutaWorkflowState) -> dict[str, Any]:
        task = state["task"]
        ticket_id = task["ticket_id"]
        delib = state.get("deliberation_result") or {}
        patch_result = state.get("patch_result") or {}
        report = state.get("verification_report") or {}
        review = state.get("peer_review_result") or {}
        hydrated = state.get("hydrated_context") or {}

        insights: list[CandidateInsight] = []
        for source in (delib, patch_result, report, review):
            for item in source.get("discovered_insights") or []:
                insights.append(CandidateInsight(**item))

        invalidated_ids = list(
            dict.fromkeys(
                [
                    *(delib.get("invalidated_knowledge_ids") or []),
                    *(patch_result.get("invalidated_knowledge_ids") or []),
                    *(report.get("invalidated_knowledge_ids") or []),
                    *(review.get("invalidated_knowledge_ids") or []),
                ]
            )
        )
        validated_ids: list[str] = []
        if state.get("pr_url"):
            for bucket in ("active", "suspect"):
                for entry in hydrated.get(bucket) or []:
                    eid = entry.get("entry_id")
                    if eid and eid not in invalidated_ids:
                        validated_ids.append(eid)

        deps.knowledge_store.record_file_touch(
            touched_files=task["target_files"],
            referenced_entry_ids=validated_ids,
        )

        failure_diags: list[str] = []
        if report and not report.get("overall_passed"):
            failure_diags = list(report.get("actionable_fix_diagnostics") or [])

        repo_candidate = state.get("workspace_path") or task.get("repo_url")
        retro_report = curator_agent.curate_post_run(
            ticket_id=ticket_id,
            repo_path=repo_candidate,
            target_files=task["target_files"],
            candidate_insights=insights,
            invalidated_entry_ids=invalidated_ids,
            validated_entry_ids=validated_ids,
            failure_diagnostics=failure_diags or None,
            session_annotations=state.get("session_annotations") or [],
            persist=deps.persist_knowledge,
        )

        if circuit_breaker is not None:
            circuit_breaker.clear_ticket_timer(ticket_id)

        final_status = (
            state["status"]
            if state["status"] in ("ESCALATED_HITL", "FAILED", "CIRCUIT_BREAKER_TRIPPED")
            else "RETROSPECTIVE_COMPLETE"
        )
        return {
            "retrospective_report": retro_report.model_dump(),
            "status": final_status,
        }

    builder = StateGraph(BatutaWorkflowState)
    builder.add_node("ingest_task", ingest_task)
    builder.add_node("hydrate_context", hydrate_context)
    builder.add_node("triage_governance_gate", triage_governance_gate)
    builder.add_node("run_deliberation", run_deliberation)
    builder.add_node("provision_sandbox", provision_sandbox)
    builder.add_node("run_implementer", run_implementer)
    builder.add_node("run_verification", run_verification)
    builder.add_node("retry_same_rank", retry_same_rank)
    builder.add_node("step_up_next_rank", step_up_next_rank)
    builder.add_node("run_peer_review", run_peer_review)
    builder.add_node("peer_review_rework", peer_review_rework)
    builder.add_node("post_patch_policy_gate", post_patch_policy_gate)
    builder.add_node("publish_draft_pr", publish_draft_pr)
    builder.add_node("hitl_escalation", hitl_escalation)
    builder.add_node("run_retrospective", run_retrospective)

    builder.add_edge(START, "ingest_task")
    builder.add_edge("ingest_task", "hydrate_context")
    builder.add_edge("hydrate_context", "triage_governance_gate")
    builder.add_edge("provision_sandbox", "run_implementer")
    builder.add_edge("retry_same_rank", "run_implementer")
    builder.add_edge("step_up_next_rank", "run_implementer")
    builder.add_edge("peer_review_rework", "run_implementer")
    builder.add_edge("publish_draft_pr", "run_retrospective")
    builder.add_edge("run_retrospective", END)

    return builder.compile(checkpointer=checkpointer)
