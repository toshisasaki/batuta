import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.graph.state import (
    BatutaPhase1State,
    HumanApprovalDecision,
    InterruptReviewPayload,
    Phase1TaskInput,
)
from batuta.knowledge.retrospective import RetrospectiveCurator
from batuta.knowledge.schemas import CandidateInsight
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import DriverKind, SandboxManager
from batuta.vcs.pr_publisher import DraftPRPublisher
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
async def create_checkpointer(postgres_dsn: str | None = None) -> AsyncIterator[Any]:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
            await saver.setup()
            yield saver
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
