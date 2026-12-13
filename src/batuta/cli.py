from __future__ import annotations

import argparse
import inspect
import json
import math
import os
import shutil
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from batuta import __version__ as BATUTA_VERSION
from batuta.cli_style import format_friendly_error, heading, status_badge
from batuta.env_loader import load_dotenv_files
from batuta.logging_config import configure_logging

if TYPE_CHECKING:
    from batuta.backlog.scheduler import DualTrackScheduler, PreemptionCoordinator
    from batuta.gateway.model_registry import ModelRegistry
    from batuta.gateway.proxy import ModelGatewayProxy
    from batuta.governance.config import GovernanceConfig
    from batuta.governance.notifications import InterruptNotifier
    from batuta.graph.state import BatutaWorkflowState, TaskInput
    from batuta.graph.workflow import WorkflowDependencies, WorkflowOptions
    from batuta.sandbox.manager import DriverKind
    from batuta.telemetry.store import TelemetryStore


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("value must be >= 1")
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("value must be >= 0")
    return value


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError("value must be > 0")
    return value


def _close_runtime_resources(
    telemetry_store: TelemetryStore | None = None,
    notifier: InterruptNotifier | None = None,
) -> None:
    if telemetry_store is not None:
        for exp in list(getattr(telemetry_store, "exporters", []) or []):
            close_fn = getattr(exp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
    if notifier is not None:
        close_fn = getattr(notifier, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def _truthy_env(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_worker_mode(args: argparse.Namespace) -> str | None:
    raw = getattr(args, "agy_coding_worker", None) or os.environ.get("BATUTA_AGY_CODING_MODE")
    if raw and str(raw).strip():
        normalized = str(raw).strip().lower()
        if normalized not in ("agy", "acp"):
            from batuta.gateway.agy_runner import AgyComplianceError

            raise AgyComplianceError(
                f"Unsupported coding worker override '{raw}'. Only 'agy' (headless print "
                "subagent) or 'acp' (Agent Client Protocol stdio server) is permitted with local "
                "agy under Antigravity Terms of Use Section 6(b)."
            )
        return normalized
    return None


def _uses_agy_acp_worker(args: argparse.Namespace, registry: ModelRegistry) -> bool:
    """Returns True when sandbox/CLI selects `coding_worker: acp` targeting local `agy acp`."""
    import yaml

    from batuta.defaults import resolve_config_path
    from batuta.workers.acp_client import AcpConfig, is_agy_acp_command

    sandbox_cfg_path = getattr(args, "sandbox_config", None)
    sb_raw: dict[str, Any] = {}
    if sandbox_cfg_path:
        try:
            resolved = resolve_config_path(sandbox_cfg_path, "sandbox.yaml")
            sb_raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
        except Exception:
            sb_raw = {}
    worker_override = _resolve_worker_mode(args)
    effective_worker = (
        (worker_override or str(sb_raw.get("coding_worker") or "auto")).strip().lower()
    )
    if effective_worker != "acp":
        return False
    acp_cfg = AcpConfig(**(sb_raw.get("acp") or {}))
    return is_agy_acp_command(acp_cfg.command, agy_binary=registry.agy_config.binary)


def _has_configured_inbound_webhooks() -> bool:
    return any(
        bool((os.environ.get(var) or "").strip())
        for var in (
            "BATUTA_GITHUB_WEBHOOK_SECRET",
            "BATUTA_GITLAB_WEBHOOK_SECRET",
            "BATUTA_FORGEJO_WEBHOOK_SECRET",
        )
    )


def _load_model_registry(args: argparse.Namespace) -> ModelRegistry:
    from batuta.gateway.agy_runner import (
        AgyCliRunner,
        AgyPermissionMode,
        validate_agy_single_user_deployment,
    )
    from batuta.gateway.model_registry import ModelRegistry

    registry = ModelRegistry(args.models_config)
    use_local_agy = bool(getattr(args, "use_local_agy", False)) or _truthy_env(
        "BATUTA_USE_LOCAL_AGY"
    )
    agy_model = getattr(args, "agy_model", None) or os.environ.get("BATUTA_AGY_MODEL") or None
    raw_perm = (
        getattr(args, "agy_permission_mode", None)
        or os.environ.get("BATUTA_AGY_PERMISSION_MODE")
        or None
    )
    agy_perm: AgyPermissionMode | None = None
    if raw_perm:
        norm_perm = str(raw_perm).strip().lower()
        if norm_perm not in ("accept-edits", "auto", "dangerously-skip-permissions"):
            raise ValueError(
                f"Invalid agy permission mode '{raw_perm}'. "
                "Expected one of: accept-edits, auto, dangerously-skip-permissions."
            )
        agy_perm = cast(AgyPermissionMode, norm_perm)
    agy_binary = os.environ.get("BATUTA_AGY_BINARY") or None

    if use_local_agy:
        registry.apply_local_agy_override(
            model=agy_model,
            permission_mode=agy_perm,
            binary=agy_binary,
        )
    elif agy_perm or agy_binary:
        if agy_perm:
            registry.config.agy.permission_mode = agy_perm
        if agy_binary:
            registry.config.agy.binary = agy_binary
        registry._agy_runner = AgyCliRunner(registry.config.agy)

    if registry.has_agy_cli or _uses_agy_acp_worker(args, registry):
        effective_pg_dsn = getattr(args, "postgres_dsn", None) or os.environ.get(
            "BATUTA_POSTGRES_DSN"
        )
        validate_agy_single_user_deployment(
            command=str(getattr(args, "command", "run") or "run"),
            postgres_dsn=effective_pg_dsn,
            concurrency=getattr(args, "concurrency", None),
        )

    return registry


def _build_deps(
    registry: ModelRegistry,
    sandbox_config: str,
    knowledge_dir: str,
    driver: DriverKind | None,
    dry_run: bool,
    proxy: ModelGatewayProxy | None,
    preemption: PreemptionCoordinator | None = None,
    governance_config_path: str = "config/governance.yaml",
    gov_cfg: GovernanceConfig | None = None,
    telemetry_db: str | None = None,
    audit_db: str | None = None,
    postgres_dsn: str | None = None,
    worker_mode: str | None = None,
    artifacts_dir: str | None = None,
) -> WorkflowDependencies:
    from batuta.artifacts import TicketArtifactStore
    from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
    from batuta.deliberation.peer_review import PostImplementationPeerReviewer
    from batuta.governance.circuit_breaker import TicketCircuitBreaker
    from batuta.governance.config import load_governance_config
    from batuta.governance.notifications import InterruptNotifier
    from batuta.governance.policies import GovernancePolicyEngine
    from batuta.graph.workflow import WorkflowDependencies
    from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
    from batuta.sandbox.manager import SandboxManager
    from batuta.storage import (
        create_audit_log,
        create_knowledge_store,
        create_telemetry_store,
    )
    from batuta.telemetry.exporters import build_exporters_from_config
    from batuta.vcs.pr_publisher import DraftPRPublisher
    from batuta.verification.gate_runner import VerificationGateRunner
    from batuta.workers.coding_harness import HeadlessCodingHarness

    knowledge_store = create_knowledge_store(knowledge_dir, postgres_dsn=postgres_dsn)
    effective_gov = gov_cfg or load_governance_config(governance_config_path)
    telemetry_store = create_telemetry_store(
        telemetry_db or ".batuta/telemetry.db",
        postgres_dsn=postgres_dsn,
        exporters=build_exporters_from_config(effective_gov.telemetry),
    )
    circuit_breaker = TicketCircuitBreaker(effective_gov.circuit_breakers, telemetry_store)
    registry.attach_telemetry(telemetry_store, circuit_breaker)
    governance_policy = GovernancePolicyEngine(effective_gov.hitl_policies)
    audit_log = create_audit_log(
        audit_db or ".batuta/governance_audit.db", postgres_dsn=postgres_dsn
    )
    notifier = InterruptNotifier(
        effective_gov.notifications,
        dashboard_base_url=(
            f"http://{effective_gov.control_server.host}:{effective_gov.control_server.port}"
        ),
    )

    return WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=SandboxManager(sandbox_config, dry_run=dry_run),
        coding_harness=HeadlessCodingHarness(worker_mode=worker_mode),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        proxy=proxy,
        driver_override=driver,
        persist_knowledge=not dry_run,
        dry_run_vcs=dry_run,
        deliberation_orchestrator=BatutaGroupChatOrchestrator(registry, dry_run=dry_run),
        peer_reviewer=PostImplementationPeerReviewer(registry, dry_run=dry_run),
        preemption_coordinator=preemption,
        curator_agent=RetrospectiveCuratorAgent(
            knowledge_store, model_registry=registry, dry_run=dry_run
        ),
        telemetry_store=telemetry_store,
        circuit_breaker=circuit_breaker,
        governance_policy=governance_policy,
        audit_log=audit_log,
        notifier=notifier,
        artifact_store=TicketArtifactStore(artifacts_dir or ".batuta/artifacts"),
    )


def _workflow_options(fast_path: bool = False) -> WorkflowOptions:
    from batuta.graph.workflow import WorkflowOptions

    if fast_path:
        return WorkflowOptions(enable_deliberation=False, enable_peer_review=False)
    return WorkflowOptions()


def _build_initial_state(task: TaskInput, thread_id: str) -> BatutaWorkflowState:
    return {
        "task": task.model_dump(),
        "thread_id": thread_id,
        "sandbox_id": None,
        "branch_name": f"batuta/{task.ticket_id}",
        "current_rank": task.initial_rank,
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


@asynccontextmanager
async def _managed_workflow_runtime(
    args: argparse.Namespace,
    *,
    registry: ModelRegistry | None = None,
    gov_cfg: GovernanceConfig | None = None,
    preemption: PreemptionCoordinator | None = None,
    fast_path: bool = False,
) -> AsyncIterator[tuple[WorkflowDependencies, Any, GovernanceConfig]]:
    import shutil
    import tempfile

    from batuta.gateway.proxy import ModelGatewayProxy
    from batuta.governance.config import load_governance_config
    from batuta.graph.workflow import build_workflow_graph, create_checkpointer

    socket_dir = Path(tempfile.mkdtemp(prefix="batuta-proxy-"))
    effective_registry = registry or _load_model_registry(args)
    effective_gov = gov_cfg or load_governance_config(args.governance_config)
    effective_worker_mode = _resolve_worker_mode(args)
    deps: WorkflowDependencies | None = None
    try:
        proxy_cm: Any = (
            nullcontext(None)
            if effective_registry.uses_agy_cli_only
            else ModelGatewayProxy(effective_registry, socket_dir=socket_dir, tcp_port=0)
        )
        if effective_registry.uses_agy_cli_only:
            proxy_obj: ModelGatewayProxy | None = None
            deps = _build_deps(
                registry=effective_registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=getattr(args, "driver", None),
                dry_run=bool(getattr(args, "dry_run", False)),
                proxy=proxy_obj,
                preemption=preemption,
                governance_config_path=args.governance_config,
                gov_cfg=effective_gov,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
                worker_mode=effective_worker_mode,
                artifacts_dir=getattr(args, "artifacts_dir", None),
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(
                    deps,
                    checkpointer=checkpointer,
                    options=_workflow_options(fast_path),
                )
                yield deps, graph, effective_gov
        else:
            async with proxy_cm as proxy:
                deps = _build_deps(
                    registry=effective_registry,
                    sandbox_config=args.sandbox_config,
                    knowledge_dir=args.knowledge_dir,
                    driver=getattr(args, "driver", None),
                    dry_run=bool(getattr(args, "dry_run", False)),
                    proxy=proxy,
                    preemption=preemption,
                    governance_config_path=args.governance_config,
                    gov_cfg=effective_gov,
                    telemetry_db=args.telemetry_db,
                    audit_db=args.audit_db,
                    postgres_dsn=args.postgres_dsn,
                    worker_mode=effective_worker_mode,
                )
                async with create_checkpointer(
                    args.postgres_dsn, sqlite_path=args.checkpoints_db
                ) as checkpointer:
                    graph = build_workflow_graph(
                        deps,
                        checkpointer=checkpointer,
                        options=_workflow_options(fast_path),
                    )
                    yield deps, graph, effective_gov
    finally:
        from batuta.workers.acp_client import get_default_acp_pool

        get_default_acp_pool().close_all()
        if deps is not None:
            _close_runtime_resources(deps.telemetry_store, deps.notifier)
        shutil.rmtree(socket_dir, ignore_errors=True)


def _build_scheduler_stack(
    args: argparse.Namespace,
) -> tuple[ModelRegistry, GovernanceConfig, Any, PreemptionCoordinator, DualTrackScheduler]:
    from batuta.artifacts import TicketArtifactStore
    from batuta.backlog.scheduler import DualTrackScheduler, PreemptionCoordinator
    from batuta.governance.config import load_governance_config
    from batuta.governance.policies import GovernancePolicyEngine
    from batuta.storage import create_backlog_store
    from batuta.triage.router import TriageRouterAgent

    registry = _load_model_registry(args)
    gov_cfg = load_governance_config(args.governance_config)
    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    preemption = PreemptionCoordinator(backlog_store)
    policy_engine = GovernancePolicyEngine(gov_cfg.hitl_policies)
    triage_router = TriageRouterAgent(registry, dry_run=args.dry_run, policy_engine=policy_engine)
    artifact_store = TicketArtifactStore(
        getattr(args, "artifacts_dir", None) or ".batuta/artifacts"
    )
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=triage_router,
        preemption=preemption,
        artifact_store=artifact_store,
    )
    return registry, gov_cfg, backlog_store, preemption, scheduler


async def _stream_workflow_events(
    graph: Any,
    input_obj: Any,
    config: dict[str, Any],
    *,
    json_events: bool = True,
    quiet: bool = False,
) -> tuple[Any, list[Any]]:
    async for event in graph.astream(input_obj, config=config):
        for node_name, node_out in event.items():
            status = node_out.get("status") if isinstance(node_out, dict) else None
            if json_events:
                print(
                    json.dumps({"event": "node_complete", "node": node_name, "status": status}),
                    flush=True,
                )
            elif not quiet:
                suffix = f" ({status})" if status else ""
                print(f"[batuta] {node_name}{suffix}", file=sys.stderr, flush=True)

    snapshot = await graph.aget_state(config)
    interrupts: list[Any] = []
    if snapshot.next:
        for task_info in getattr(snapshot, "tasks", []) or []:
            for intr in getattr(task_info, "interrupts", []) or []:
                interrupts.append(getattr(intr, "value", intr))
    return snapshot, interrupts


async def _run_task(args: argparse.Namespace) -> int:
    from batuta.graph.state import TaskInput

    raw_task = json.loads(Path(args.task_file).read_text(encoding="utf-8"))
    task = TaskInput(**raw_task)
    thread_id = f"batuta-{task.ticket_id}"
    config = {"configurable": {"thread_id": thread_id}}

    async with _managed_workflow_runtime(args, fast_path=bool(args.fast_path)) as (_, graph, _):
        snapshot, interrupts = await _stream_workflow_events(
            graph, _build_initial_state(task, thread_id), config, json_events=True
        )
        if snapshot.next:
            print(
                json.dumps(
                    {
                        "event": "hitl_interrupt",
                        "thread_id": thread_id,
                        "interrupts": interrupts,
                    },
                    indent=2,
                )
            )
            return 2

        values = snapshot.values
        summary: dict[str, object] = {
            "event": "workflow_complete",
            "thread_id": thread_id,
            "status": values.get("status"),
            "pr_url": values.get("pr_url"),
            "attempt_number": values.get("attempt_number"),
            "current_rank": values.get("current_rank"),
            "retrospective_report": values.get("retrospective_report"),
        }
        if values.get("deliberation_result"):
            summary["deliberation_turns"] = (values.get("deliberation_result") or {}).get(
                "turns_used"
            )
        if values.get("peer_review_result"):
            summary["peer_review_approved"] = (values.get("peer_review_result") or {}).get(
                "approved"
            )
        print(json.dumps(summary, indent=2))
        return 1 if values.get("status") == "FAILED" else 0


async def _resume_task(args: argparse.Namespace) -> int:
    if args.decision == "REVISE" and not args.instructions:
        print("Error: --instructions is required when --decision is REVISE", file=sys.stderr)
        return 1

    from langgraph.types import Command

    from batuta.graph.state import HumanApprovalDecision

    decision = HumanApprovalDecision(
        thread_id=args.thread_id,
        decision=args.decision,
        reviewer_identity=args.reviewer,
        revision_instructions=args.instructions,
    )
    config = {"configurable": {"thread_id": args.thread_id}}

    async with _managed_workflow_runtime(
        args, fast_path=bool(getattr(args, "fast_path", False))
    ) as (_, graph, _):
        snapshot, interrupts = await _stream_workflow_events(
            graph, Command(resume=decision.model_dump()), config, json_events=True
        )
        if snapshot.next:
            print(
                json.dumps(
                    {
                        "event": "hitl_interrupt",
                        "thread_id": args.thread_id,
                        "interrupts": interrupts,
                    },
                    indent=2,
                )
            )
            return 2

        values = snapshot.values
        print(
            json.dumps(
                {
                    "event": "workflow_resumed_complete",
                    "thread_id": args.thread_id,
                    "status": values.get("status"),
                    "pr_url": values.get("pr_url"),
                    "retrospective_report": values.get("retrospective_report"),
                },
                indent=2,
            )
        )
        return 1 if values.get("status") == "FAILED" else 0


def _cmd_scan(args: argparse.Namespace) -> int:
    from batuta.backlog.github_sync import GitHubIssueSync
    from batuta.backlog.scheduler import DualTrackScheduler
    from batuta.governance.circuit_breaker import TicketCircuitBreaker
    from batuta.governance.config import load_governance_config
    from batuta.governance.policies import GovernancePolicyEngine
    from batuta.scanner.analyzer import ScannerAnalyzerAgent
    from batuta.scanner.static_collectors import StaticAnalysisCollector
    from batuta.storage import (
        create_backlog_store,
        create_knowledge_store,
        create_telemetry_store,
    )
    from batuta.telemetry.exporters import build_exporters_from_config
    from batuta.triage.router import TriageRouterAgent
    from batuta.triage.schemas import IncomingWorkItem

    registry = _load_model_registry(args)
    gov_cfg = load_governance_config(args.governance_config)
    telemetry_store = create_telemetry_store(
        args.telemetry_db,
        postgres_dsn=args.postgres_dsn,
        exporters=build_exporters_from_config(gov_cfg.telemetry),
    )
    try:
        circuit_breaker = TicketCircuitBreaker(gov_cfg.circuit_breakers, telemetry_store)
        registry.attach_telemetry(telemetry_store, circuit_breaker)
        policy_engine = GovernancePolicyEngine(gov_cfg.hitl_policies)

        knowledge_store = create_knowledge_store(args.knowledge_dir, postgres_dsn=args.postgres_dsn)
        backlog_store = create_backlog_store(args.backlog_db, postgres_dsn=args.postgres_dsn)
        triage_router = TriageRouterAgent(
            registry, dry_run=args.dry_run, policy_engine=policy_engine
        )
        scheduler = DualTrackScheduler(backlog_store=backlog_store, triage_router=triage_router)
        collector = StaticAnalysisCollector(enable_cli_scanners=bool(args.enable_cli_scanners))
        scanner = ScannerAnalyzerAgent(
            model_registry=registry,
            knowledge_store=knowledge_store,
            collector=collector,
            dry_run=args.dry_run,
        )

        summary = scanner.scan_repository(
            args.repo,
            since_ref=args.since,
            max_files=int(args.max_files),
        )
        queued_count = 0
        duplicate_count = 0
        published_issues: list[int] = []

        for finding in summary.vetted_findings:
            issue_num: int | None = None
            if args.publish_github_issues:
                issue_num = GitHubIssueSync.publish_finding_issue(
                    finding, dry_run=args.dry_run, repo_path=args.repo
                )
                if issue_num is not None:
                    published_issues.append(issue_num)

            target_files = list(dict.fromkeys(loc.file_path for loc in finding.affected_locations))
            item = IncomingWorkItem(
                ticket_id=finding.finding_id,
                source="AUTONOMOUS_SCANNER",
                title=finding.title,
                description=(
                    f"{finding.root_cause_analysis}\n\n"
                    f"Reproduction: {finding.reproduction_hypothesis}\n"
                    f"Fix: {finding.suggested_fix_direction}"
                ),
                repo_url=args.repo,
                target_files=target_files,
                labels=["type:bug", "agent:queued"],
                finding_category=finding.category,
                finding_severity=finding.severity,
                github_issue_number=issue_num,
            )
            ticket, _ = scheduler.submit_work_item(item)
            if ticket.status == "DUPLICATE":
                duplicate_count += 1
            else:
                queued_count += 1

        payload = {
            "event": "scan_complete",
            "repo": args.repo,
            "scanned_files_count": summary.scanned_files_count,
            "raw_findings_count": summary.raw_findings_count,
            "vetted_findings_count": len(summary.vetted_findings),
            "queued_count": queued_count,
            "duplicate_count": duplicate_count,
            "published_issues": published_issues,
        }
        if getattr(args, "format", "json") == "text":
            print(heading(f"Batuta Scan ({args.repo})"))
            print(
                f"  Files scanned: {payload['scanned_files_count']} | "
                f"Raw findings: {payload['raw_findings_count']} | "
                f"Vetted: {payload['vetted_findings_count']}"
            )
            print(
                f"  Queued: {payload['queued_count']} | Duplicates: {payload['duplicate_count']} | "
                f"Published issues: {len(published_issues)}"
            )
        else:
            print(json.dumps(payload, indent=2))
        return 0
    finally:
        _close_runtime_resources(telemetry_store)


def _cmd_inject_feature(args: argparse.Namespace) -> int:
    import uuid

    from batuta.backlog.scheduler import DualTrackScheduler
    from batuta.governance.circuit_breaker import TicketCircuitBreaker
    from batuta.governance.config import load_governance_config
    from batuta.governance.policies import GovernancePolicyEngine
    from batuta.storage import create_backlog_store, create_telemetry_store
    from batuta.telemetry.exporters import build_exporters_from_config
    from batuta.triage.router import TriageRouterAgent
    from batuta.triage.schemas import IncomingWorkItem

    registry = _load_model_registry(args)
    gov_cfg = load_governance_config(args.governance_config)
    telemetry_store = create_telemetry_store(
        args.telemetry_db,
        postgres_dsn=args.postgres_dsn,
        exporters=build_exporters_from_config(gov_cfg.telemetry),
    )
    try:
        circuit_breaker = TicketCircuitBreaker(gov_cfg.circuit_breakers, telemetry_store)
        registry.attach_telemetry(telemetry_store, circuit_breaker)
        policy_engine = GovernancePolicyEngine(gov_cfg.hitl_policies)

        backlog_store = create_backlog_store(args.backlog_db, postgres_dsn=args.postgres_dsn)
        triage_router = TriageRouterAgent(
            registry, dry_run=args.dry_run, policy_engine=policy_engine
        )
        scheduler = DualTrackScheduler(backlog_store=backlog_store, triage_router=triage_router)

        ticket_id = args.ticket_id or f"FEAT-{uuid.uuid4().hex[:6].upper()}"
        item = IncomingWorkItem(
            ticket_id=ticket_id,
            source="HUMAN_CLI",
            title=args.title,
            description=args.description,
            repo_url=args.repo,
            target_files=list(args.target_files),
            labels=["type:feature"],
        )
        ticket, decision = scheduler.submit_work_item(item)
        payload = {
            "event": "feature_injected",
            "ticket": ticket.model_dump(exclude={"embedding"}),
            "preempt_active_track_b": decision.preempt_active_track_b,
        }
        if getattr(args, "format", "json") == "text":
            print(
                f"{heading('Feature Injected:')} {ticket.ticket_id} "
                f"[{ticket.track}] P{ticket.priority_score} ({ticket.status})"
            )
            print(f"  Title: {ticket.title}")
            if decision.preempt_active_track_b:
                print("  Preemption: Track B preemption signal dispatched.")
        else:
            print(json.dumps(payload, indent=2))
        return 0
    finally:
        _close_runtime_resources(telemetry_store)


def _format_worker_cycle(outcome: dict[str, Any]) -> dict[str, Any]:
    return {
        "event": "worker_cycle_complete",
        "ticket_id": outcome["ticket_id"],
        "track": outcome["track"],
        "priority_score": outcome["priority_score"],
        "resumed_from_preemption": outcome["resumed_from_preemption"],
        "queue_status": outcome["queue_status"],
        "pr_url": outcome["pr_url"],
    }


async def _cmd_worker_once(args: argparse.Namespace) -> int:
    registry, gov_cfg, _, preemption, scheduler = _build_scheduler_stack(args)
    async with _managed_workflow_runtime(
        args, registry=registry, gov_cfg=gov_cfg, preemption=preemption
    ) as (_, graph, _):
        outcome = await scheduler.arun_next_ticket(graph)
        if outcome is None:
            print(json.dumps({"event": "queue_empty"}, indent=2))
            return 0
        print(json.dumps(_format_worker_cycle(outcome), indent=2))
        return 0


async def _cmd_worker(args: argparse.Namespace) -> int:
    from batuta.backlog.scheduler import default_worker_concurrency, run_worker_loop
    from batuta.gateway.agy_runner import AgyComplianceError, validate_agy_single_user_deployment

    try:
        registry, gov_cfg, _, preemption, scheduler = _build_scheduler_stack(args)
        uses_local_agy = registry.has_agy_cli or _uses_agy_acp_worker(args, registry)
        if uses_local_agy:
            effective_pg_dsn = args.postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
            validate_agy_single_user_deployment(
                command="worker",
                postgres_dsn=effective_pg_dsn,
                concurrency=args.concurrency,
            )
    except AgyComplianceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    effective_concurrency = (
        1
        if (uses_local_agy and args.concurrency is None)
        else (args.concurrency if args.concurrency is not None else default_worker_concurrency())
    )

    def _emit_cycle(outcome: dict[str, Any]) -> None:
        print(json.dumps(_format_worker_cycle(outcome)), flush=True)

    async with _managed_workflow_runtime(
        args, registry=registry, gov_cfg=gov_cfg, preemption=preemption
    ) as (_, graph, _):
        await run_worker_loop(
            scheduler,
            graph,
            poll_interval=args.poll_interval,
            max_cycles=args.max_cycles,
            concurrency=effective_concurrency,
            on_cycle_complete=_emit_cycle,
        )
        return 0


def _cmd_post_merge(args: argparse.Namespace) -> int:
    from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
    from batuta.storage import create_backlog_store, create_knowledge_store

    registry = _load_model_registry(args)
    knowledge_store = create_knowledge_store(args.knowledge_dir, postgres_dsn=args.postgres_dsn)
    backlog_store = create_backlog_store(args.backlog_db, postgres_dsn=args.postgres_dsn)
    if backlog_store.get_ticket(args.ticket_id) is not None:
        backlog_store.update_status(args.ticket_id, "MERGED")

    curator = RetrospectiveCuratorAgent(
        store=knowledge_store, model_registry=registry, dry_run=args.dry_run
    )
    report = curator.sync_merged_pr(
        ticket_id=args.ticket_id,
        repo_path=args.repo,
        merge_commit_sha=args.merge_sha,
        persist=not args.dry_run,
    )
    if getattr(args, "format", "json") == "text":
        data = report.model_dump()
        print(heading(f"Post-Merge Memory Sync ({args.ticket_id})"))
        print(
            f"  Created: {len(data.get('created_entries', []))} | "
            f"Updated: {len(data.get('updated_entries', []))} | "
            f"Suspect: {len(data.get('flagged_suspect', []))}"
        )
    else:
        print(json.dumps(report.model_dump(), indent=2))
    return 0


def _cmd_telemetry(args: argparse.Namespace) -> int:
    from batuta.storage import create_telemetry_store

    store = create_telemetry_store(args.telemetry_db, postgres_dsn=args.postgres_dsn)
    metrics = store.get_dashboard_metrics()
    out = metrics.model_dump()
    if args.export_jsonl:
        exported = store.export_to_jsonl(args.export_jsonl)
        out["exported_jsonl_spans"] = exported
        out["exported_jsonl_path"] = args.export_jsonl
    if getattr(args, "format", "json") == "text":
        print(heading("Batuta Telemetry Summary"))
        print(
            f"  Tickets: {out['total_tickets_tracked']} | Tokens: {out['total_tokens']} | "
            f"Saved by hydration: {out['estimated_tokens_saved_by_hydration']}"
        )
        print(
            f"  Daily cost: ${out['daily_cost_usd']:.4f} | "
            f"Total cost: ${out['total_cost_usd']:.4f} | "
            f"Pass rate: {out['verification_pass_rate'] * 100:.1f}%"
        )
        if out.get("exported_jsonl_path"):
            print(
                f"  Exported: {out['exported_jsonl_spans']} spans -> {out['exported_jsonl_path']}"
            )
    else:
        print(json.dumps(out, indent=2))
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    import yaml

    from batuta.benchmark.runner import BenchmarkSuiteRunner

    registry = _load_model_registry(args)
    runner = BenchmarkSuiteRunner(registry)
    if args.live:
        report = runner.run_live_replay(
            args.benchmarks_config,
            sandbox_config=args.sandbox_config,
            governance_config=args.governance_config,
            dry_run_sandbox=args.dry_run,
            write_overrides_path=args.write_overrides,
        )
    else:
        report = runner.run(args.benchmarks_config)
        if args.write_overrides:
            out_path = Path(args.write_overrides)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                yaml.safe_dump(
                    {"agent_overrides": report.recommended_agent_overrides},
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
    if getattr(args, "format", "json") == "text":
        print(heading("Batuta Routing Benchmark Report"))
        print(f"  Recommended profile: {report.recommended_profile}")
        for prof in report.evaluated_profiles:
            print(
                f"  - {prof.profile_name}: resolution={prof.resolution_rate * 100:.1f}% "
                f"({prof.cases_resolved}/{prof.cases_total}) | "
                f"cost=${prof.total_estimated_cost_usd:.4f} | tokens={prof.total_tokens}"
            )
        print(f"  Rationale: {report.rationale}")
    else:
        print(json.dumps(report.model_dump(), indent=2))
    return 0


async def _cmd_mcp_stdio(args: argparse.Namespace) -> int:
    from batuta.mcp_server.protocol import McpJsonRpcHandler, arun_stdio_server
    from batuta.mcp_server.service import BatutaControlService

    registry, gov_cfg, backlog_store, preemption, scheduler = _build_scheduler_stack(args)
    async with _managed_workflow_runtime(
        args, registry=registry, gov_cfg=gov_cfg, preemption=preemption
    ) as (deps, graph, _):
        assert deps.telemetry_store is not None and deps.audit_log is not None
        service = BatutaControlService(
            graph=graph,
            backlog_store=backlog_store,
            scheduler=scheduler,
            knowledge_store=deps.knowledge_store,
            telemetry_store=deps.telemetry_store,
            audit_log=deps.audit_log,
            notifier=deps.notifier,
            repo_path=getattr(args, "repo", "."),
            artifact_store=deps.artifact_store,
        )
        await arun_stdio_server(McpJsonRpcHandler(service))
    return 0


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return (
            "microsoft"
            in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
        )
    except OSError:
        return False


def _open_browser_url(url: str) -> bool:
    """Opens a URL in the host browser cleanly across Windows, macOS, Linux, and WSL2."""
    import subprocess
    import webbrowser

    if _is_wsl():
        wslview = shutil.which("wslview")
        if wslview:
            try:
                subprocess.Popen(
                    [wslview, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                return True
            except OSError:
                pass
        cmd_exe = shutil.which("cmd.exe") or (
            "/mnt/c/Windows/System32/cmd.exe"
            if Path("/mnt/c/Windows/System32/cmd.exe").is_file()
            else None
        )
        if cmd_exe:
            try:
                subprocess.Popen(
                    [cmd_exe, "/c", "start", "", url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except OSError:
                pass
        return False

    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return False

    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def _resolve_serve_auth_token(
    host: str,
    explicit_token: str | None,
) -> tuple[str, bool]:
    """Resolves control server token; auto-generates an ephemeral token on loopback hosts only."""
    import secrets

    configured = (explicit_token or os.environ.get("BATUTA_CONTROL_TOKEN") or "").strip()
    if configured:
        return configured, False
    if host.strip().lower() in _LOOPBACK_HOSTS:
        return secrets.token_urlsafe(24), True
    raise ValueError(
        f"Refusing to bind non-loopback interface '{host}' without authentication. "
        "Set BATUTA_CONTROL_TOKEN (or .batuta/.env) or pass --auth-token."
    )


async def _cmd_serve(args: argparse.Namespace) -> int:
    try:
        effective_token, token_auto_generated = _resolve_serve_auth_token(
            args.host, args.auth_token
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    import asyncio

    from batuta.backlog.github_sync import GitHubIssueSync
    from batuta.backlog.scheduler import default_worker_concurrency, run_worker_loop
    from batuta.gateway.agy_runner import AgyComplianceError, validate_agy_single_user_deployment
    from batuta.mcp_server.http_server import BatutaControlHttpServer
    from batuta.mcp_server.service import BatutaControlService

    try:
        registry, gov_cfg, backlog_store, preemption, scheduler = _build_scheduler_stack(args)
        uses_local_agy = registry.has_agy_cli or _uses_agy_acp_worker(args, registry)
        if uses_local_agy:
            effective_pg_dsn = args.postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
            validate_agy_single_user_deployment(
                command="serve",
                host=args.host,
                postgres_dsn=effective_pg_dsn,
                require_signed_reviewer_tokens=(
                    gov_cfg.control_server.require_signed_reviewer_tokens
                ),
                webhooks_configured=_has_configured_inbound_webhooks(),
                concurrency=args.concurrency,
            )
    except AgyComplianceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    async with _managed_workflow_runtime(
        args, registry=registry, gov_cfg=gov_cfg, preemption=preemption
    ) as (deps, graph, effective_gov):
        assert deps.telemetry_store is not None and deps.audit_log is not None
        service = BatutaControlService(
            graph=graph,
            backlog_store=backlog_store,
            scheduler=scheduler,
            knowledge_store=deps.knowledge_store,
            telemetry_store=deps.telemetry_store,
            audit_log=deps.audit_log,
            notifier=deps.notifier,
            repo_path=getattr(args, "repo", "."),
            artifact_store=deps.artifact_store,
        )
        deps.on_phase_event = service.record_execution_progress
        gh_sync = GitHubIssueSync(
            scheduler=scheduler, curator_agent=deps.curator_agent, repo_path=args.repo
        )
        worker_task: asyncio.Task[list[dict[str, Any]]] | None = None
        listener_task: asyncio.Task[None] | None = None

        def _broadcast_worker_cycle(outcome: dict[str, Any]) -> None:
            summary_payload = {
                "ticket_id": outcome.get("ticket_id"),
                "track": outcome.get("track"),
                "queue_status": outcome.get("queue_status"),
                "pr_url": outcome.get("pr_url"),
            }
            service.publish_event("worker_cycle_complete", summary_payload)
            if outcome.get("queue_status") == "ESCALATED_HITL":
                service.publish_event("hitl_interrupt", summary_payload)

        async with BatutaControlHttpServer(
            service,
            host=args.host,
            port=args.port,
            auth_token=effective_token,
            github_sync=gh_sync,
            require_signed_reviewer_tokens=(
                effective_gov.control_server.require_signed_reviewer_tokens
            ),
            trust_proxy_headers=effective_gov.control_server.trust_proxy_headers,
        ) as server:
            effective_pg_dsn = args.postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
            if effective_pg_dsn:
                listener_task = asyncio.create_task(service.listen_cluster_events(effective_pg_dsn))
            effective_concurrency = (
                1
                if (uses_local_agy and args.concurrency is None)
                else (
                    args.concurrency
                    if args.concurrency is not None
                    else default_worker_concurrency()
                )
            )
            service.set_worker_pool_status(
                enabled=bool(args.with_worker),
                concurrency=effective_concurrency if args.with_worker else 0,
            )
            if args.with_worker:
                worker_task = asyncio.create_task(
                    run_worker_loop(
                        scheduler,
                        graph,
                        poll_interval=args.poll_interval,
                        concurrency=effective_concurrency,
                        on_cycle_complete=_broadcast_worker_cycle,
                        on_node_progress=service.record_execution_progress,
                        trace_tracker=service.trace_tracker,
                    )
                )
            display_host = f"[{args.host}]" if ":" in args.host else args.host
            dashboard_url = f"http://{display_host}:{server.bound_port}/"
            if not getattr(args, "quiet", False):
                worker_label = (
                    f"enabled ({effective_concurrency} slot(s))" if args.with_worker else "disabled"
                )
                if token_auto_generated:
                    print(
                        "\nBatuta Control Server started (localhost ephemeral token):\n"
                        f"  Dashboard : {dashboard_url}\n"
                        f"  Token     : {effective_token}\n"
                        f"  Worker    : {worker_label}\n"
                        "  Tip       : Run `batuta setup` or set BATUTA_CONTROL_TOKEN in .batuta/.env to persist.\n",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    dotenv_file = Path(args.repo).resolve() / ".batuta" / ".env"
                    token_src = (
                        "--auth-token"
                        if args.auth_token
                        else (
                            f".batuta/.env ({dotenv_file})"
                            if dotenv_file.is_file()
                            else "BATUTA_CONTROL_TOKEN env"
                        )
                    )
                    token_line = (
                        f"  Token     : {effective_token}\n"
                        if getattr(args, "show_token", False)
                        else f"  Auth      : configured via {token_src} (pass --show-token to print)\n"
                    )
                    print(
                        "\nBatuta Control Server started:\n"
                        f"  Dashboard : {dashboard_url}\n"
                        f"{token_line}"
                        f"  Worker    : {worker_label}\n",
                        file=sys.stderr,
                        flush=True,
                    )
            if getattr(args, "open", False):
                opened = _open_browser_url(dashboard_url)
                if not opened and not getattr(args, "quiet", False):
                    print(
                        f"Open Batuta Dashboard in your browser: {dashboard_url}",
                        file=sys.stderr,
                        flush=True,
                    )
            print(
                json.dumps(
                    {
                        "event": "control_server_started",
                        "host": args.host,
                        "port": server.bound_port,
                        "dashboard_url": dashboard_url,
                        "with_worker": bool(args.with_worker),
                        "concurrency": effective_concurrency if args.with_worker else 0,
                        "ephemeral_token_generated": token_auto_generated,
                    }
                ),
                flush=True,
            )
            try:
                await asyncio.Event().wait()
            finally:
                for bg in (worker_task, listener_task):
                    if bg is not None:
                        bg.cancel()
                        await asyncio.gather(bg, return_exceptions=True)
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    from batuta.cli_diagnostics import run_init, run_interactive_init

    interactive = bool(getattr(args, "interactive", False))
    report = (
        run_interactive_init(args.repo, force=args.force)
        if interactive
        else run_init(args.repo, force=args.force)
    )
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(f"Initialized Batuta in {report['repo']}")
        if report["created"]:
            print(f"  Created: {', '.join(report['created'])}")
        if report["skipped"]:
            print(f"  Skipped (existing): {', '.join(report['skipped'])}")
        if report.get("dotenv_path"):
            print(f"  Secrets saved: {report['dotenv_path']}")
        print("Next steps:")
        for step in report["next_steps"]:
            print(f"  $ {step}")
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    args.interactive = True
    return _cmd_init(args)


def _cmd_doctor(args: argparse.Namespace) -> int:
    from batuta.cli_diagnostics import format_doctor_text, run_doctor

    report = run_doctor(
        args.repo,
        models_config=args.models_config,
        sandbox_config=args.sandbox_config,
        checkpoints_db=args.checkpoints_db,
        postgres_dsn=args.postgres_dsn,
        use_local_agy=bool(getattr(args, "use_local_agy", False)),
        agy_model=getattr(args, "agy_model", None),
        agy_permission_mode=getattr(args, "agy_permission_mode", None),
        agy_coding_worker=getattr(args, "agy_coding_worker", None),
    )
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_doctor_text(report))
    return 1 if report["overall_status"] == "FAIL" else 0


def _cmd_status(args: argparse.Namespace) -> int:
    from batuta.cli_diagnostics import format_status_text, run_status

    report = run_status(
        args.repo,
        backlog_db=args.backlog_db,
        telemetry_db=args.telemetry_db,
        checkpoints_db=args.checkpoints_db,
        knowledge_dir=args.knowledge_dir,
        governance_config=args.governance_config,
        postgres_dsn=args.postgres_dsn,
    )
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_status_text(report))
    return 0


async def _run_interactive_approve(
    args: argparse.Namespace,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> int:
    from batuta.cli_diagnostics import (
        acollect_pending_interrupts_detailed,
        detect_default_reviewer,
    )

    pending = await acollect_pending_interrupts_detailed(
        args.repo,
        checkpoints_db=args.checkpoints_db,
        postgres_dsn=args.postgres_dsn,
        thread_id=args.thread_id,
    )
    if not pending:
        if args.format == "json":
            output_fn(json.dumps({"event": "approve_complete", "decisions": []}, indent=2))
        else:
            output_fn("No pending HITL approvals.")
        return 0

    from langgraph.types import Command

    from batuta.graph.state import HumanApprovalDecision

    reviewer = args.reviewer or detect_default_reviewer(args.repo)
    decisions_made: list[dict[str, Any]] = []

    async with _managed_workflow_runtime(
        args, fast_path=bool(getattr(args, "fast_path", False))
    ) as (_, graph, _):
        for idx, item in enumerate(pending, start=1):
            tid = str(item["thread_id"])
            output_fn(
                f"\n[{idx}/{len(pending)}] Thread: {tid} | Ticket: {item.get('ticket_id') or '-'} | "
                f"Risk: {item.get('risk_level', 'HIGH')}"
            )
            output_fn(f"  Reason  : {item.get('trigger_reason', '')}")
            if item.get("architectural_summary"):
                output_fn(f"  Summary : {item['architectural_summary']}")
            if item.get("security_verdict_summary"):
                output_fn(f"  Security: {item['security_verdict_summary']}")
            if item.get("diff_stat_summary"):
                output_fn(f"  Diff    : {item['diff_stat_summary']}")

            chosen_decision: str | None = None
            revision_instructions: str | None = None
            while True:
                raw = (
                    input_fn(
                        f"Action for {tid} as {reviewer} "
                        "([a]pprove / [r]evise / [x]abort / [d]iff / [s]kip): "
                    )
                    .strip()
                    .lower()
                )
                if raw in ("d", "diff"):
                    diff_text = str(item.get("latest_git_diff") or "").strip()
                    output_fn(diff_text or "(no git diff recorded in checkpoint)")
                    continue
                if raw in ("", "s", "skip"):
                    output_fn(f"Skipped {tid}.")
                    break
                if raw in ("a", "approve"):
                    chosen_decision = "APPROVE"
                    break
                if raw in ("x", "abort"):
                    chosen_decision = "ABORT"
                    break
                if raw in ("r", "revise"):
                    instr = input_fn("Revision instructions: ").strip()
                    if not instr:
                        output_fn("Revision instructions cannot be empty; try again.")
                        continue
                    chosen_decision = "REVISE"
                    revision_instructions = instr
                    break
                output_fn("Invalid choice. Enter a, r, x, d, or s.")

            if chosen_decision is None:
                continue

            decision_obj = HumanApprovalDecision(
                thread_id=tid,
                decision=chosen_decision,  # type: ignore[arg-type]
                reviewer_identity=reviewer,
                revision_instructions=revision_instructions,
            )
            cfg = {"configurable": {"thread_id": tid}}
            snapshot, _ = await _stream_workflow_events(
                graph,
                Command(resume=decision_obj.model_dump()),
                cfg,
                json_events=False,
                quiet=bool(getattr(args, "quiet", False)),
            )
            values = snapshot.values
            record = {
                "thread_id": tid,
                "decision": chosen_decision,
                "reviewer_identity": reviewer,
                "status": values.get("status"),
                "pr_url": values.get("pr_url"),
            }
            decisions_made.append(record)
            if args.format != "json":
                output_fn(
                    f"  -> {tid}: {chosen_decision} submitted "
                    f"(status={record['status']}, pr={record['pr_url']})"
                )

    if args.format == "json":
        output_fn(json.dumps({"event": "approve_complete", "decisions": decisions_made}, indent=2))
    return 0


async def _cmd_approve(args: argparse.Namespace) -> int:
    return await _run_interactive_approve(args)


def _cmd_config(args: argparse.Namespace) -> int:
    if args.config_command == "show":
        from batuta.cli_diagnostics import format_config_show_text, run_config_show

        report = run_config_show(
            args.repo,
            models_config=args.models_config,
            sandbox_config=args.sandbox_config,
            governance_config=args.governance_config,
            benchmarks_config=args.benchmarks_config,
            use_local_agy=bool(getattr(args, "use_local_agy", False)),
            agy_model=getattr(args, "agy_model", None),
            agy_permission_mode=getattr(args, "agy_permission_mode", None),
            agy_coding_worker=getattr(args, "agy_coding_worker", None),
        )
        if args.format == "json":
            print(json.dumps(report, indent=2))
        else:
            print(format_config_show_text(report))
        return 0
    return 1


def _cmd_completion(args: argparse.Namespace) -> int:
    from batuta.cli_completion import generate_completion_script

    print(generate_completion_script(build_parser(), args.shell), end="")
    return 0


async def _cmd_fix(args: argparse.Namespace) -> int:
    import uuid

    from batuta.graph.state import TaskInput
    from batuta.triage.file_finder import discover_relevant_files

    prompt_text = args.prompt.strip()
    ticket_id = args.ticket_id or f"FIX-{uuid.uuid4().hex[:6].upper()}"
    title = (args.title or prompt_text[:72]).strip()
    repo_path = str(Path(args.repo).resolve())
    registry = _load_model_registry(args)
    target_files = (
        list(args.files)
        if args.files
        else discover_relevant_files(
            repo_path,
            f"{title}\n{prompt_text}",
            embedder=registry.build_embedder(),
        )
    )
    task = TaskInput(
        ticket_id=ticket_id,
        repo_url=repo_path,
        base_branch=args.base_branch,
        title=title,
        description=prompt_text,
        target_files=target_files,
    )
    thread_id = f"batuta-{task.ticket_id}"
    config = {"configurable": {"thread_id": thread_id}}

    async with _managed_workflow_runtime(
        args, registry=registry, fast_path=bool(args.fast_path)
    ) as (_, graph, _):
        snapshot, interrupts = await _stream_workflow_events(
            graph,
            _build_initial_state(task, thread_id),
            config,
            json_events=(args.format == "json"),
            quiet=bool(getattr(args, "quiet", False)),
        )
        if snapshot.next:
            if args.format == "json":
                print(
                    json.dumps(
                        {
                            "event": "hitl_interrupt",
                            "thread_id": thread_id,
                            "interrupts": interrupts,
                        },
                        indent=2,
                    )
                )
            else:
                print(f"HITL Interrupt paused on {thread_id}")
                print(
                    f"Resume: batuta resume --thread-id {thread_id} "
                    f"--decision APPROVE --reviewer <you>"
                )
            return 2

        values = snapshot.values
        summary = {
            "event": "workflow_complete",
            "thread_id": thread_id,
            "ticket_id": task.ticket_id,
            "target_files": target_files,
            "status": values.get("status"),
            "pr_url": values.get("pr_url"),
            "attempt_number": values.get("attempt_number"),
            "current_rank": values.get("current_rank"),
        }
        if args.format == "json":
            print(json.dumps(summary, indent=2))
        else:
            print(
                f"Batuta fix complete ({task.ticket_id}): status={summary['status']} "
                f"targets={target_files} pr={summary['pr_url']}"
            )
        return 1 if values.get("status") == "FAILED" else 0


def _cmd_token(args: argparse.Namespace) -> int:
    if args.token_command == "issue":
        from batuta.governance.auth import ReviewerTokenManager

        secret = args.auth_token or os.environ.get("BATUTA_CONTROL_TOKEN") or ""
        if not secret:
            print(
                "Error: --auth-token or BATUTA_CONTROL_TOKEN is required to issue signed tokens.",
                file=sys.stderr,
            )
            return 1
        mgr = ReviewerTokenManager(secret)
        ttl_seconds = int(args.ttl_hours * 3600)
        tok = mgr.issue_token(args.reviewer, role=args.role, ttl_seconds=ttl_seconds)
        claims = mgr.verify_token(tok)
        if args.format == "json":
            print(
                json.dumps(
                    {
                        "event": "reviewer_token_issued",
                        "reviewer_identity": args.reviewer,
                        "role": args.role,
                        "jti": claims.jti,
                        "kid": claims.kid,
                        "ttl_seconds": ttl_seconds,
                        "token": tok,
                    },
                    indent=2,
                )
            )
        else:
            print(tok)
        return 0
    if args.token_command == "revoke":
        from batuta.storage import create_audit_log

        audit_log = create_audit_log(args.audit_db, postgres_dsn=args.postgres_dsn)
        audit_log.revoke_token(args.jti, revoked_by=args.reviewer, reason=args.reason or "")
        print(
            json.dumps(
                {
                    "event": "reviewer_token_revoked",
                    "jti": args.jti,
                    "revoked_by": args.reviewer,
                    "reason": args.reason or "",
                },
                indent=2,
            )
        )
        return 0
    return 1


def _cmd_sandbox(args: argparse.Namespace) -> int:
    from batuta.sandbox.profiles import build_sandbox_image, inspect_sandbox_config

    if args.sandbox_command == "build":
        res = build_sandbox_image(
            profile=args.profile,
            tag=args.tag,
            docker_dir=args.docker_dir,
            dry_run=args.dry_run,
        )
        print(
            json.dumps(
                {
                    "event": "sandbox_build_complete",
                    "profile": args.profile,
                    "command": res.command,
                    "exit_code": res.exit_code,
                    "stdout": res.stdout.strip(),
                    "stderr": res.stderr.strip(),
                },
                indent=2,
            )
        )
        return 0 if res.exit_code == 0 else res.exit_code
    if args.sandbox_command == "inspect":
        info = inspect_sandbox_config(args.sandbox_config)
        if getattr(args, "format", "json") == "text":
            img_status = status_badge("PASS" if info["image_present"] else "WARN")
            print(heading("Batuta Sandbox Configuration"))
            print(f"  Config  : {info['config_path']}")
            print(
                f"  Runtime : driver={info['default_driver']} | engine={info['container_engine']} | "
                f"gvisor={info['gvisor_enabled']} | reuse={info['reuse_container']}"
            )
            print(
                f"  Image   : {img_status} {info['docker_image']} (profile={info['docker_profile']})"
            )
        else:
            print(json.dumps(info, indent=2))
        return 0
    return 1


def _cmd_gc(args: argparse.Namespace) -> int:
    from batuta.storage import create_audit_log, create_backlog_store, create_telemetry_store

    dsn = args.postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    active_threads: set[str] = set()
    if dsn or Path(args.backlog_db).exists():
        backlog_store = create_backlog_store(args.backlog_db, postgres_dsn=dsn)
        active_threads = {t.thread_id for t in backlog_store.list_active_for_dedup()}

    pruned_threads: list[str] = []
    if not dsn and Path(args.checkpoints_db).exists():
        from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver

        saver = SqliteCheckpointSaver(args.checkpoints_db)
        pruned_threads = saver.prune_older_than(
            args.older_than_days,
            active_thread_ids=active_threads,
            dry_run=args.dry_run,
        )

    pruned_spans = 0
    if dsn or Path(args.telemetry_db).exists():
        tel_store = create_telemetry_store(args.telemetry_db, postgres_dsn=dsn)
        pruned_spans = tel_store.prune_spans_older_than(args.older_than_days, dry_run=args.dry_run)

    pruned_tokens = 0
    if dsn or Path(args.audit_db).exists():
        audit_log = create_audit_log(args.audit_db, postgres_dsn=dsn)
        pruned_tokens = audit_log.prune_revoked_tokens_older_than(
            args.older_than_days, dry_run=args.dry_run
        )

    pruned_artifacts: list[str] = []
    artifacts_root = Path(getattr(args, "artifacts_dir", None) or ".batuta/artifacts")
    if artifacts_root.is_dir():
        from batuta.artifacts import TicketArtifactStore

        active_ticket_ids = {tid.removeprefix("batuta-") for tid in active_threads}
        pruned_artifacts = TicketArtifactStore(artifacts_root).prune_older_than(
            args.older_than_days,
            active_ticket_ids=active_ticket_ids,
            dry_run=args.dry_run,
        )

    report = {
        "event": "gc_complete",
        "dry_run": bool(args.dry_run),
        "older_than_days": int(args.older_than_days),
        "pruned_checkpoint_threads": pruned_threads,
        "pruned_telemetry_spans": pruned_spans,
        "pruned_revoked_tokens": pruned_tokens,
        "pruned_artifact_dirs": pruned_artifacts,
    }
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        prefix = "[DRY RUN] Would prune" if args.dry_run else "Pruned"
        print(
            f"{prefix} (> {args.older_than_days}d): "
            f"{len(pruned_threads)} checkpoint thread(s), "
            f"{pruned_spans} telemetry span(s), "
            f"{pruned_tokens} revoked token(s), "
            f"{len(pruned_artifacts)} artifact dir(s)."
        )
    return 0


def _add_verbosity_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)
    parser.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS)


def _add_config_args(
    parser: argparse.ArgumentParser,
    *,
    models: bool = False,
    sandbox: bool = False,
    governance: bool = False,
) -> None:
    if models:
        parser.add_argument("--models-config", default="config/models.yaml")
        parser.add_argument(
            "--use-local-agy",
            action="store_true",
            default=False,
            help=(
                "Delegate planning, coding, and review to local Antigravity CLI (agy) headless "
                "subagents (single-user local workstation only)"
            ),
        )
        parser.add_argument(
            "--agy-model",
            default=None,
            help="Override model ID for all ranks under --use-local-agy (default: rank-tiered models + effort)",
        )
        parser.add_argument(
            "--agy-permission-mode",
            choices=["accept-edits", "auto", "dangerously-skip-permissions"],
            default=None,
            help="Permission mode for local agy coding worker (default: accept-edits with --sandbox)",
        )
        parser.add_argument(
            "--agy-coding-worker",
            choices=["agy", "acp"],
            default=None,
            help="Opt-in coding worker when using local agy: 'agy' (default one-shot) or 'acp' (persistent `agy acp` stdio session)",
        )
    if sandbox:
        parser.add_argument("--sandbox-config", default="config/sandbox.yaml")
    if governance:
        parser.add_argument("--governance-config", default="config/governance.yaml")


def _add_storage_args(
    parser: argparse.ArgumentParser,
    *,
    backlog: bool = False,
    telemetry: bool = False,
    audit: bool = False,
    checkpoints: bool = False,
    knowledge: bool = False,
    postgres: bool = True,
) -> None:
    if backlog:
        parser.add_argument("--backlog-db", default=".batuta/backlog.db")
    if knowledge:
        parser.add_argument("--knowledge-dir", default=".batuta/knowledge")
    if telemetry:
        parser.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    if audit:
        parser.add_argument("--audit-db", default=".batuta/governance_audit.db")
    if checkpoints:
        parser.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    if postgres:
        parser.add_argument("--postgres-dsn", default=None)


def _add_workflow_args(
    parser: argparse.ArgumentParser,
    *,
    backlog: bool = False,
    fast_path: bool = False,
    driver: bool = True,
    dry_run: bool = True,
) -> None:
    if fast_path:
        parser.add_argument(
            "--fast-path",
            action="store_true",
            help="Skip multi-agent deliberation and peer review for lightweight runs",
        )
    _add_config_args(parser, models=True, sandbox=True, governance=True)
    _add_storage_args(
        parser,
        backlog=backlog,
        knowledge=True,
        telemetry=True,
        audit=True,
        checkpoints=True,
        postgres=True,
    )
    if driver:
        parser.add_argument(
            "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
        )
    if dry_run:
        parser.add_argument("--dry-run", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="batuta", description="Batuta Autonomous Engineering CLI")
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"batuta {BATUTA_VERSION}",
        help="Show Batuta version and exit",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", default=False, help="Enable DEBUG logging on stderr"
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress live progress lines and non-error logs on stderr",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_cmd(
        name: str, help_text: str, handler: Callable[[argparse.Namespace], Any]
    ) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(handler=handler)
        _add_verbosity_args(p)
        return p

    run_p = _add_cmd("run", "Execute a JSON task", _run_task)
    run_p.add_argument("--task-file", required=True, help="Path to TaskInput JSON file")
    _add_workflow_args(run_p, fast_path=True)

    res_p = _add_cmd("resume", "Resume an interrupted HITL thread", _resume_task)
    res_p.add_argument("--thread-id", required=True)
    res_p.add_argument("--decision", choices=["APPROVE", "REVISE", "ABORT"], required=True)
    res_p.add_argument("--reviewer", required=True)
    res_p.add_argument("--instructions", default=None)
    _add_workflow_args(res_p, fast_path=True)

    scan_p = _add_cmd("scan", "Scan repository for autonomous Track B bugs", _cmd_scan)
    scan_p.add_argument("--repo", default=".")
    _add_config_args(scan_p, models=True, governance=True)
    _add_storage_args(scan_p, backlog=True, telemetry=True, knowledge=True)
    scan_p.add_argument("--enable-cli-scanners", action="store_true")
    scan_p.add_argument(
        "--since", default=None, help="Incremental scan of files changed since git ref"
    )
    scan_p.add_argument("--max-files", type=_positive_int, default=200)
    scan_p.add_argument("--publish-github-issues", action="store_true")
    scan_p.add_argument("--dry-run", action="store_true")
    scan_p.add_argument("--format", choices=["json", "text"], default="json")

    inj_p = _add_cmd(
        "inject-feature", "Inject a priority Track A feature request", _cmd_inject_feature
    )
    inj_p.add_argument("--ticket-id", default=None)
    inj_p.add_argument("--title", required=True)
    inj_p.add_argument("--description", required=True)
    inj_p.add_argument("--target-files", nargs="+", required=True)
    inj_p.add_argument("--repo", default=".")
    _add_config_args(inj_p, models=True, governance=True)
    _add_storage_args(inj_p, backlog=True, telemetry=True, knowledge=True)
    inj_p.add_argument("--dry-run", action="store_true")
    inj_p.add_argument("--format", choices=["json", "text"], default="json")

    wrk_p = _add_cmd(
        "worker-once", "Claim and execute the highest-priority queued item", _cmd_worker_once
    )
    _add_workflow_args(wrk_p, backlog=True)

    wrkd_p = _add_cmd("worker", "Run continuous autonomous worker loop", _cmd_worker)
    _add_workflow_args(wrkd_p, backlog=True)
    wrkd_p.add_argument("--poll-interval", type=_positive_float, default=2.0)
    wrkd_p.add_argument("--max-cycles", type=_positive_int, default=None)
    wrkd_p.add_argument(
        "--concurrency",
        type=_positive_int,
        default=None,
        help="Concurrent ticket workers (default: min(N/2, 4) based on CPU count)",
    )

    pm_p = _add_cmd("post-merge", "Synchronize knowledge store after PR merge", _cmd_post_merge)
    pm_p.add_argument("--ticket-id", required=True)
    pm_p.add_argument("--repo", default=".")
    pm_p.add_argument("--merge-sha", default="HEAD")
    _add_config_args(pm_p, models=True)
    _add_storage_args(pm_p, backlog=True, knowledge=True)
    pm_p.add_argument("--dry-run", action="store_true")
    pm_p.add_argument("--format", choices=["json", "text"], default="json")

    tel_p = _add_cmd("telemetry", "Print telemetry dashboard metrics", _cmd_telemetry)
    _add_storage_args(tel_p, telemetry=True)
    tel_p.add_argument("--export-jsonl", default=None)
    tel_p.add_argument("--format", choices=["json", "text"], default="json")

    bench_p = _add_cmd(
        "benchmark", "Run N-tier routing benchmark optimization suite", _cmd_benchmark
    )
    bench_p.add_argument("--benchmarks-config", default="config/benchmarks.yaml")
    _add_config_args(bench_p, models=True, sandbox=True, governance=True)
    bench_p.add_argument("--live", action="store_true")
    bench_p.add_argument("--dry-run", action="store_true")
    bench_p.add_argument("--write-overrides", default=None)
    bench_p.add_argument("--format", choices=["json", "text"], default="json")

    mcp_p = _add_cmd("mcp-stdio", "Run MCP Control Server over stdin/stdout", _cmd_mcp_stdio)
    _add_workflow_args(mcp_p, backlog=True)

    srv_p = _add_cmd("serve", "Run HTTP/SSE MCP Server & Mobile PWA Dashboard", _cmd_serve)
    srv_p.add_argument("--host", default="127.0.0.1")
    srv_p.add_argument("--port", type=int, default=8765)
    srv_p.add_argument("--auth-token", default=None)
    srv_p.add_argument("--repo", default=".")
    _add_workflow_args(srv_p, backlog=True)
    srv_p.add_argument("--with-worker", action="store_true")
    srv_p.add_argument("--poll-interval", type=_positive_float, default=2.0)
    srv_p.add_argument(
        "--concurrency",
        type=_positive_int,
        default=None,
        help="Concurrent ticket workers when --with-worker is enabled (default: min(N/2, 4))",
    )
    srv_p.add_argument(
        "--open",
        action="store_true",
        help="Open the Mobile PWA Dashboard in the default browser after startup",
    )
    srv_p.add_argument(
        "--show-token",
        action="store_true",
        help="Print the configured BATUTA_CONTROL_TOKEN on stderr at startup",
    )

    init_p = _add_cmd("init", "Initialize .batuta/ config and knowledge store in a repo", _cmd_init)
    init_p.add_argument("--repo", default=".")
    init_p.add_argument("--force", action="store_true")
    init_p.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Run guided interactive setup wizard for provider preset, sandbox profile, and .env",
    )
    init_p.add_argument("--format", choices=["text", "json"], default="text")

    setup_p = _add_cmd("setup", "Guided interactive setup wizard (alias for `init -i`)", _cmd_setup)
    setup_p.add_argument("--repo", default=".")
    setup_p.add_argument("--force", action="store_true")
    setup_p.add_argument("--format", choices=["text", "json"], default="text")

    doc_p = _add_cmd("doctor", "Run pre-flight environment diagnostics", _cmd_doctor)
    doc_p.add_argument("--repo", default=".")
    _add_config_args(doc_p, models=True, sandbox=True)
    _add_storage_args(doc_p, checkpoints=True)
    doc_p.add_argument("--format", choices=["text", "json"], default="text")

    st_p = _add_cmd("status", "Show pending HITL interrupts, backlog, budget & memory", _cmd_status)
    st_p.add_argument("--repo", default=".")
    _add_config_args(st_p, governance=True)
    _add_storage_args(st_p, backlog=True, telemetry=True, checkpoints=True, knowledge=True)
    st_p.add_argument("--format", choices=["text", "json"], default="text")

    app_p = _add_cmd(
        "approve",
        "Interactively inspect diffs and approve, revise, or abort pending HITL interrupts",
        _cmd_approve,
    )
    app_p.add_argument("--repo", default=".")
    app_p.add_argument("--thread-id", default=None, help="Optional specific thread ID to review")
    app_p.add_argument(
        "--reviewer",
        default=None,
        help="Reviewer identity (defaults to git config user.email or OS user)",
    )
    _add_workflow_args(app_p, fast_path=True)
    app_p.add_argument("--format", choices=["text", "json"], default="text")

    cfg_p = _add_cmd(
        "config", "Inspect active Batuta configuration sources and settings", _cmd_config
    )
    cfg_sub = cfg_p.add_subparsers(dest="config_command", required=True)
    cfg_show = cfg_sub.add_parser(
        "show", help="Print resolved config paths, N-tier ranks, sandbox runtime & circuit breakers"
    )
    _add_verbosity_args(cfg_show)
    cfg_show.add_argument("--repo", default=".")
    _add_config_args(cfg_show, models=True, sandbox=True, governance=True)
    cfg_show.add_argument("--benchmarks-config", default="config/benchmarks.yaml")
    cfg_show.add_argument("--format", choices=["text", "json"], default="text")

    fix_p = _add_cmd("fix", "Run an ad-hoc governed fix without writing a task JSON", _cmd_fix)
    fix_p.add_argument("prompt", help="Natural-language description of the fix or change")
    fix_p.add_argument("--repo", default=".")
    fix_p.add_argument("--files", nargs="+", default=None)
    fix_p.add_argument("--title", default=None)
    fix_p.add_argument("--ticket-id", default=None)
    fix_p.add_argument("--base-branch", default="main")
    _add_workflow_args(fix_p, fast_path=True)
    fix_p.add_argument("--format", choices=["text", "json"], default="text")

    tok_p = _add_cmd("token", "Manage signed reviewer bearer tokens", _cmd_token)
    tok_sub = tok_p.add_subparsers(dest="token_command", required=True)
    tok_issue = tok_sub.add_parser("issue", help="Issue an HMAC-SHA256 signed reviewer token")
    _add_verbosity_args(tok_issue)
    tok_issue.add_argument("--reviewer", required=True)
    tok_issue.add_argument("--role", choices=["admin", "reviewer", "operator"], default="reviewer")
    tok_issue.add_argument("--ttl-hours", type=_positive_float, default=24.0)
    tok_issue.add_argument("--auth-token", default=None)
    tok_issue.add_argument("--format", choices=["text", "json"], default="text")

    tok_rev = tok_sub.add_parser("revoke", help="Revoke an issued reviewer token by jti")
    _add_verbosity_args(tok_rev)
    tok_rev.add_argument("--jti", required=True)
    tok_rev.add_argument("--reviewer", default="admin")
    tok_rev.add_argument("--reason", default="")
    _add_storage_args(tok_rev, audit=True)

    sb_p = _add_cmd("sandbox", "Build and inspect sandbox container profiles", _cmd_sandbox)
    sb_sub = sb_p.add_subparsers(dest="sandbox_command", required=True)
    sb_build = sb_sub.add_parser("build", help="Build a hardened Batuta sandbox container image")
    _add_verbosity_args(sb_build)
    sb_build.add_argument(
        "--profile",
        choices=["python", "node", "rust", "go", "polyglot"],
        default="python",
    )
    sb_build.add_argument("--tag", default=None)
    sb_build.add_argument("--docker-dir", default="docker")
    sb_build.add_argument("--dry-run", action="store_true")

    sb_insp = sb_sub.add_parser("inspect", help="Inspect active sandbox configuration & image")
    _add_verbosity_args(sb_insp)
    _add_config_args(sb_insp, sandbox=True)
    sb_insp.add_argument("--format", choices=["json", "text"], default="json")

    gc_p = _add_cmd(
        "gc",
        "Prune completed checkpoints, old telemetry spans, and expired revoked tokens",
        _cmd_gc,
    )
    gc_p.add_argument("--older-than-days", type=_non_negative_int, default=30)
    _add_storage_args(gc_p, checkpoints=True, backlog=True, telemetry=True, audit=True)
    gc_p.add_argument("--dry-run", action="store_true")
    gc_p.add_argument("--format", choices=["text", "json"], default="json")

    comp_p = _add_cmd(
        "completion",
        "Generate shell completion script (bash, zsh, fish, or powershell)",
        _cmd_completion,
    )
    comp_p.add_argument("shell", choices=["bash", "zsh", "fish", "powershell"])

    return parser


def _is_friendly_cli_error(exc: BaseException) -> bool:
    if isinstance(exc, (FileNotFoundError, ValueError, RuntimeError)):
        return True
    yaml_mod = sys.modules.get("yaml")
    return yaml_mod is not None and isinstance(exc, yaml_mod.YAMLError)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    load_dotenv_files(getattr(args, "repo", "."))
    verbose = bool(getattr(args, "verbose", False))
    configure_logging(
        verbose=verbose,
        quiet=bool(getattr(args, "quiet", False)),
    )
    handler = getattr(args, "handler", None)
    if handler is None:
        return 1
    try:
        result = handler(args)
        if inspect.iscoroutine(result):
            import asyncio

            return int(asyncio.run(result))
        return int(result)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        if not _is_friendly_cli_error(exc) or verbose:
            raise
        print(format_friendly_error(exc, stream=sys.stderr), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
