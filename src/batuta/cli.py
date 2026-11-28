import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from langgraph.types import Command

from batuta.backlog.github_sync import GitHubIssueSync
from batuta.backlog.scheduler import (
    DualTrackScheduler,
    PreemptionCoordinator,
    default_worker_concurrency,
    run_worker_loop,
)
from batuta.benchmark.runner import BenchmarkSuiteRunner
from batuta.cli_diagnostics import (
    format_doctor_text,
    format_status_text,
    run_doctor,
    run_init,
    run_status,
)
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.gateway.model_registry import ModelRegistry
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.governance.auth import ReviewerTokenManager
from batuta.governance.circuit_breaker import TicketCircuitBreaker
from batuta.governance.config import load_governance_config
from batuta.governance.notifications import InterruptNotifier
from batuta.governance.policies import GovernancePolicyEngine
from batuta.graph.state import BatutaWorkflowState, HumanApprovalDecision, TaskInput
from batuta.graph.workflow import (
    WorkflowDependencies,
    WorkflowOptions,
    build_workflow_graph,
    create_checkpointer,
)
from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
from batuta.logging_config import configure_logging
from batuta.mcp_server.http_server import BatutaControlHttpServer
from batuta.mcp_server.protocol import McpJsonRpcHandler, arun_stdio_server
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import DriverKind, SandboxManager
from batuta.sandbox.profiles import build_sandbox_image, inspect_sandbox_config
from batuta.scanner.analyzer import ScannerAnalyzerAgent
from batuta.scanner.static_collectors import StaticAnalysisCollector
from batuta.storage import (
    create_audit_log,
    create_backlog_store,
    create_knowledge_store,
    create_telemetry_store,
)
from batuta.telemetry.exporters import build_exporters_from_config
from batuta.triage.file_finder import discover_relevant_files
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _build_deps(
    registry: ModelRegistry,
    sandbox_config: str,
    knowledge_dir: str,
    driver: DriverKind | None,
    dry_run: bool,
    proxy: ModelGatewayProxy | None,
    preemption: PreemptionCoordinator | None = None,
    governance_config_path: str = "config/governance.yaml",
    telemetry_db: str | None = None,
    audit_db: str | None = None,
    postgres_dsn: str | None = None,
) -> WorkflowDependencies:
    knowledge_store = create_knowledge_store(knowledge_dir, postgres_dsn=postgres_dsn)
    gov_cfg = load_governance_config(governance_config_path)
    telemetry_store = create_telemetry_store(
        telemetry_db or ".batuta/telemetry.db",
        postgres_dsn=postgres_dsn,
        exporters=build_exporters_from_config(gov_cfg.telemetry),
    )
    circuit_breaker = TicketCircuitBreaker(gov_cfg.circuit_breakers, telemetry_store)
    registry.attach_telemetry(telemetry_store, circuit_breaker)
    governance_policy = GovernancePolicyEngine(gov_cfg.hitl_policies)
    audit_log = create_audit_log(
        audit_db or ".batuta/governance_audit.db", postgres_dsn=postgres_dsn
    )
    notifier = InterruptNotifier(
        gov_cfg.notifications,
        dashboard_base_url=f"http://{gov_cfg.control_server.host}:{gov_cfg.control_server.port}",
    )

    return WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=SandboxManager(sandbox_config, dry_run=dry_run),
        coding_harness=HeadlessCodingHarness(),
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
    )


def _workflow_options(fast_path: bool = False) -> WorkflowOptions:
    if fast_path:
        return WorkflowOptions(enable_deliberation=False, enable_peer_review=False)
    return WorkflowOptions()


async def _run_task(args: argparse.Namespace) -> int:
    raw_task = json.loads(Path(args.task_file).read_text(encoding="utf-8"))
    task = TaskInput(**raw_task)
    thread_id = f"batuta-{task.ticket_id}"
    config = {"configurable": {"thread_id": thread_id}}

    proxy_base = (
        Path("/tmp/opencode") if Path("/tmp/opencode").exists() else Path(tempfile.gettempdir())
    )
    socket_dir = proxy_base / f"batuta-proxy-{uuid.uuid4().hex[:8]}"
    registry = ModelRegistry(args.models_config)

    try:
        async with ModelGatewayProxy(registry, socket_dir=socket_dir, tcp_port=0) as proxy:
            deps = _build_deps(
                registry=registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=args.driver,
                dry_run=args.dry_run,
                proxy=proxy,
                governance_config_path=args.governance_config,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(
                    deps,
                    checkpointer=checkpointer,
                    options=_workflow_options(args.fast_path),
                )
                initial_state: BatutaWorkflowState = {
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

                async for event in graph.astream(initial_state, config=config):
                    for node_name, node_out in event.items():
                        status = node_out.get("status") if isinstance(node_out, dict) else None
                        print(
                            json.dumps(
                                {"event": "node_complete", "node": node_name, "status": status}
                            ),
                            flush=True,
                        )

                snapshot = await graph.aget_state(config)
                if snapshot.next:
                    interrupts = []
                    for task_info in getattr(snapshot, "tasks", []) or []:
                        for intr in getattr(task_info, "interrupts", []) or []:
                            interrupts.append(getattr(intr, "value", intr))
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
                return 0
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


async def _resume_task(args: argparse.Namespace) -> int:
    if args.decision == "REVISE" and not args.instructions:
        print("Error: --instructions is required when --decision is REVISE", file=sys.stderr)
        return 1

    decision = HumanApprovalDecision(
        thread_id=args.thread_id,
        decision=args.decision,
        reviewer_identity=args.reviewer,
        revision_instructions=args.instructions,
    )
    config = {"configurable": {"thread_id": args.thread_id}}

    proxy_base = (
        Path("/tmp/opencode") if Path("/tmp/opencode").exists() else Path(tempfile.gettempdir())
    )
    socket_dir = proxy_base / f"batuta-proxy-{uuid.uuid4().hex[:8]}"
    registry = ModelRegistry(args.models_config)

    try:
        async with ModelGatewayProxy(registry, socket_dir=socket_dir, tcp_port=0) as proxy:
            deps = _build_deps(
                registry=registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=args.driver,
                dry_run=args.dry_run,
                proxy=proxy,
                governance_config_path=args.governance_config,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(deps, checkpointer=checkpointer)
                async for event in graph.astream(
                    Command(resume=decision.model_dump()), config=config
                ):
                    for node_name, node_out in event.items():
                        status = node_out.get("status") if isinstance(node_out, dict) else None
                        print(
                            json.dumps(
                                {"event": "node_complete", "node": node_name, "status": status}
                            ),
                            flush=True,
                        )

                snapshot = await graph.aget_state(config)
                if snapshot.next:
                    interrupts = []
                    for task_info in getattr(snapshot, "tasks", []) or []:
                        for intr in getattr(task_info, "interrupts", []) or []:
                            interrupts.append(getattr(intr, "value", intr))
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
                return 0
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def _cmd_scan(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
    gov_cfg = load_governance_config(getattr(args, "governance_config", "config/governance.yaml"))
    telemetry_store = create_telemetry_store(
        getattr(args, "telemetry_db", ".batuta/telemetry.db"),
        postgres_dsn=getattr(args, "postgres_dsn", None),
        exporters=build_exporters_from_config(gov_cfg.telemetry),
    )
    circuit_breaker = TicketCircuitBreaker(gov_cfg.circuit_breakers, telemetry_store)
    registry.attach_telemetry(telemetry_store, circuit_breaker)
    policy_engine = GovernancePolicyEngine(gov_cfg.hitl_policies)

    knowledge_store = create_knowledge_store(
        args.knowledge_dir, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    triage_router = TriageRouterAgent(registry, dry_run=args.dry_run, policy_engine=policy_engine)
    scheduler = DualTrackScheduler(backlog_store=backlog_store, triage_router=triage_router)
    collector = StaticAnalysisCollector(
        enable_cli_scanners=bool(getattr(args, "enable_cli_scanners", False))
    )
    scanner = ScannerAnalyzerAgent(
        model_registry=registry,
        knowledge_store=knowledge_store,
        collector=collector,
        dry_run=args.dry_run,
    )

    summary = scanner.scan_repository(
        args.repo,
        since_ref=getattr(args, "since", None),
        max_files=int(getattr(args, "max_files", 200)),
    )
    queued_count = 0
    duplicate_count = 0
    published_issues: list[int] = []

    for finding in summary.vetted_findings:
        issue_num: int | None = None
        if args.publish_github_issues:
            issue_num = GitHubIssueSync.publish_finding_issue(finding, dry_run=args.dry_run)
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

    print(
        json.dumps(
            {
                "event": "scan_complete",
                "repo": args.repo,
                "scanned_files_count": summary.scanned_files_count,
                "raw_findings_count": summary.raw_findings_count,
                "vetted_findings_count": len(summary.vetted_findings),
                "queued_count": queued_count,
                "duplicate_count": duplicate_count,
                "published_issues": published_issues,
            },
            indent=2,
        )
    )
    return 0


def _cmd_inject_feature(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
    gov_cfg = load_governance_config(getattr(args, "governance_config", "config/governance.yaml"))
    telemetry_store = create_telemetry_store(
        getattr(args, "telemetry_db", ".batuta/telemetry.db"),
        postgres_dsn=getattr(args, "postgres_dsn", None),
        exporters=build_exporters_from_config(gov_cfg.telemetry),
    )
    circuit_breaker = TicketCircuitBreaker(gov_cfg.circuit_breakers, telemetry_store)
    registry.attach_telemetry(telemetry_store, circuit_breaker)
    policy_engine = GovernancePolicyEngine(gov_cfg.hitl_policies)

    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    triage_router = TriageRouterAgent(registry, dry_run=args.dry_run, policy_engine=policy_engine)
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
    print(
        json.dumps(
            {
                "event": "feature_injected",
                "ticket": ticket.model_dump(exclude={"embedding"}),
                "preempt_active_track_b": decision.preempt_active_track_b,
            },
            indent=2,
        )
    )
    return 0


async def _cmd_worker_once(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    gov_cfg = load_governance_config(args.governance_config)
    policy_engine = GovernancePolicyEngine(gov_cfg.hitl_policies)
    triage_router = TriageRouterAgent(registry, dry_run=args.dry_run, policy_engine=policy_engine)
    preemption = PreemptionCoordinator(backlog_store)
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=triage_router,
        preemption=preemption,
    )

    proxy_base = (
        Path("/tmp/opencode") if Path("/tmp/opencode").exists() else Path(tempfile.gettempdir())
    )
    socket_dir = proxy_base / f"batuta-proxy-{uuid.uuid4().hex[:8]}"

    try:
        async with ModelGatewayProxy(registry, socket_dir=socket_dir, tcp_port=0) as proxy:
            deps = _build_deps(
                registry=registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=args.driver,
                dry_run=args.dry_run,
                proxy=proxy,
                preemption=preemption,
                governance_config_path=args.governance_config,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(deps, checkpointer=checkpointer)
                outcome = await scheduler.arun_next_ticket(graph)
                if outcome is None:
                    print(json.dumps({"event": "queue_empty"}, indent=2))
                    return 0
                print(
                    json.dumps(
                        {
                            "event": "worker_cycle_complete",
                            "ticket_id": outcome["ticket_id"],
                            "track": outcome["track"],
                            "priority_score": outcome["priority_score"],
                            "resumed_from_preemption": outcome["resumed_from_preemption"],
                            "queue_status": outcome["queue_status"],
                            "pr_url": outcome["pr_url"],
                        },
                        indent=2,
                    )
                )
                return 0
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


async def _cmd_worker(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    gov_cfg = load_governance_config(args.governance_config)
    policy_engine = GovernancePolicyEngine(gov_cfg.hitl_policies)
    triage_router = TriageRouterAgent(registry, dry_run=args.dry_run, policy_engine=policy_engine)
    preemption = PreemptionCoordinator(backlog_store)
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=triage_router,
        preemption=preemption,
    )

    proxy_base = (
        Path("/tmp/opencode") if Path("/tmp/opencode").exists() else Path(tempfile.gettempdir())
    )
    socket_dir = proxy_base / f"batuta-proxy-{uuid.uuid4().hex[:8]}"

    def _emit_cycle(outcome: dict[str, Any]) -> None:
        print(
            json.dumps(
                {
                    "event": "worker_cycle_complete",
                    "ticket_id": outcome["ticket_id"],
                    "track": outcome["track"],
                    "priority_score": outcome["priority_score"],
                    "resumed_from_preemption": outcome["resumed_from_preemption"],
                    "queue_status": outcome["queue_status"],
                    "pr_url": outcome["pr_url"],
                }
            ),
            flush=True,
        )

    try:
        async with ModelGatewayProxy(registry, socket_dir=socket_dir, tcp_port=0) as proxy:
            deps = _build_deps(
                registry=registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=args.driver,
                dry_run=args.dry_run,
                proxy=proxy,
                preemption=preemption,
                governance_config_path=args.governance_config,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(deps, checkpointer=checkpointer)
                await run_worker_loop(
                    scheduler,
                    graph,
                    poll_interval=args.poll_interval,
                    max_cycles=args.max_cycles,
                    concurrency=args.concurrency,
                    on_cycle_complete=_emit_cycle,
                )
                return 0
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def _cmd_post_merge(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
    knowledge_store = create_knowledge_store(
        args.knowledge_dir, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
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
    print(json.dumps(report.model_dump(), indent=2))
    return 0


def _cmd_telemetry(args: argparse.Namespace) -> int:
    store = create_telemetry_store(
        args.telemetry_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    metrics = store.get_dashboard_metrics()
    out = metrics.model_dump()
    if args.export_jsonl:
        exported = store.export_to_jsonl(args.export_jsonl)
        out["exported_jsonl_spans"] = exported
        out["exported_jsonl_path"] = args.export_jsonl
    print(json.dumps(out, indent=2))
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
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
            import yaml

            out_path = Path(args.write_overrides)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                yaml.safe_dump(
                    {"agent_overrides": report.recommended_agent_overrides},
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
    print(json.dumps(report.model_dump(), indent=2))
    return 0


async def _cmd_mcp_stdio(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    preemption = PreemptionCoordinator(backlog_store)
    policy_engine = GovernancePolicyEngine(
        load_governance_config(args.governance_config).hitl_policies
    )
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=TriageRouterAgent(
            registry, dry_run=args.dry_run, policy_engine=policy_engine
        ),
        preemption=preemption,
    )
    proxy_base = (
        Path("/tmp/opencode") if Path("/tmp/opencode").exists() else Path(tempfile.gettempdir())
    )
    socket_dir = proxy_base / f"batuta-proxy-{uuid.uuid4().hex[:8]}"

    try:
        async with ModelGatewayProxy(registry, socket_dir=socket_dir, tcp_port=0) as proxy:
            deps = _build_deps(
                registry=registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=None,
                dry_run=args.dry_run,
                proxy=proxy,
                preemption=preemption,
                governance_config_path=args.governance_config,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(deps, checkpointer=checkpointer)
                assert deps.telemetry_store is not None and deps.audit_log is not None
                service = BatutaControlService(
                    graph=graph,
                    backlog_store=backlog_store,
                    scheduler=scheduler,
                    knowledge_store=deps.knowledge_store,
                    telemetry_store=deps.telemetry_store,
                    audit_log=deps.audit_log,
                    notifier=deps.notifier,
                )
                await arun_stdio_server(McpJsonRpcHandler(service))
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)
    return 0


async def _cmd_serve(args: argparse.Namespace) -> int:
    registry = ModelRegistry(args.models_config)
    backlog_store = create_backlog_store(
        args.backlog_db, postgres_dsn=getattr(args, "postgres_dsn", None)
    )
    preemption = PreemptionCoordinator(backlog_store)
    policy_engine = GovernancePolicyEngine(
        load_governance_config(args.governance_config).hitl_policies
    )
    scheduler = DualTrackScheduler(
        backlog_store=backlog_store,
        triage_router=TriageRouterAgent(
            registry, dry_run=args.dry_run, policy_engine=policy_engine
        ),
        preemption=preemption,
    )
    proxy_base = (
        Path("/tmp/opencode") if Path("/tmp/opencode").exists() else Path(tempfile.gettempdir())
    )
    socket_dir = proxy_base / f"batuta-proxy-{uuid.uuid4().hex[:8]}"

    try:
        async with ModelGatewayProxy(registry, socket_dir=socket_dir, tcp_port=0) as proxy:
            deps = _build_deps(
                registry=registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=None,
                dry_run=args.dry_run,
                proxy=proxy,
                preemption=preemption,
                governance_config_path=args.governance_config,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(deps, checkpointer=checkpointer)
                assert deps.telemetry_store is not None and deps.audit_log is not None
                service = BatutaControlService(
                    graph=graph,
                    backlog_store=backlog_store,
                    scheduler=scheduler,
                    knowledge_store=deps.knowledge_store,
                    telemetry_store=deps.telemetry_store,
                    audit_log=deps.audit_log,
                    notifier=deps.notifier,
                )
                gh_sync = GitHubIssueSync(
                    scheduler=scheduler, curator_agent=deps.curator_agent, repo_path="."
                )
                worker_task: asyncio.Task[list[dict[str, Any]]] | None = None
                listener_task: asyncio.Task[None] | None = None
                gov_cfg = load_governance_config(args.governance_config)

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
                    auth_token=args.auth_token,
                    github_sync=gh_sync,
                    require_signed_reviewer_tokens=gov_cfg.control_server.require_signed_reviewer_tokens,
                    trust_proxy_headers=gov_cfg.control_server.trust_proxy_headers,
                ) as server:
                    effective_pg_dsn = args.postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
                    if effective_pg_dsn:
                        listener_task = asyncio.create_task(
                            service.listen_cluster_events(effective_pg_dsn)
                        )
                    effective_concurrency = (
                        args.concurrency
                        if args.concurrency is not None
                        else default_worker_concurrency()
                    )
                    if args.with_worker:
                        worker_task = asyncio.create_task(
                            run_worker_loop(
                                scheduler,
                                graph,
                                poll_interval=args.poll_interval,
                                concurrency=effective_concurrency,
                                on_cycle_complete=_broadcast_worker_cycle,
                            )
                        )
                    print(
                        json.dumps(
                            {
                                "event": "control_server_started",
                                "host": args.host,
                                "port": server.bound_port,
                                "dashboard_url": f"http://{args.host}:{server.bound_port}/",
                                "with_worker": bool(args.with_worker),
                                "concurrency": effective_concurrency if args.with_worker else 0,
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
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    report = run_init(args.repo, force=args.force)
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(f"Initialized Batuta in {report['repo']}")
        if report["created"]:
            print(f"  Created: {', '.join(report['created'])}")
        if report["skipped"]:
            print(f"  Skipped (existing): {', '.join(report['skipped'])}")
        print("Next steps:")
        for step in report["next_steps"]:
            print(f"  $ {step}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(
        args.repo,
        models_config=args.models_config,
        sandbox_config=args.sandbox_config,
        checkpoints_db=args.checkpoints_db,
        postgres_dsn=args.postgres_dsn,
    )
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_doctor_text(report))
    return 1 if report["overall_status"] == "FAIL" else 0


def _cmd_status(args: argparse.Namespace) -> int:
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


async def _cmd_fix(args: argparse.Namespace) -> int:
    prompt_text = args.prompt.strip()
    ticket_id = args.ticket_id or f"FIX-{uuid.uuid4().hex[:6].upper()}"
    title = (args.title or prompt_text[:72]).strip()
    repo_path = str(Path(args.repo).resolve())
    registry = ModelRegistry(args.models_config)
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

    proxy_base = (
        Path("/tmp/opencode") if Path("/tmp/opencode").exists() else Path(tempfile.gettempdir())
    )
    socket_dir = proxy_base / f"batuta-proxy-{uuid.uuid4().hex[:8]}"

    try:
        async with ModelGatewayProxy(registry, socket_dir=socket_dir, tcp_port=0) as proxy:
            deps = _build_deps(
                registry=registry,
                sandbox_config=args.sandbox_config,
                knowledge_dir=args.knowledge_dir,
                driver=args.driver,
                dry_run=args.dry_run,
                proxy=proxy,
                governance_config_path=args.governance_config,
                telemetry_db=args.telemetry_db,
                audit_db=args.audit_db,
                postgres_dsn=args.postgres_dsn,
            )
            async with create_checkpointer(
                args.postgres_dsn, sqlite_path=args.checkpoints_db
            ) as checkpointer:
                graph = build_workflow_graph(
                    deps,
                    checkpointer=checkpointer,
                    options=_workflow_options(args.fast_path),
                )
                initial_state: BatutaWorkflowState = {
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
                async for event in graph.astream(initial_state, config=config):
                    for node_name, node_out in event.items():
                        status = node_out.get("status") if isinstance(node_out, dict) else None
                        if args.format == "json":
                            print(
                                json.dumps(
                                    {"event": "node_complete", "node": node_name, "status": status}
                                ),
                                flush=True,
                            )
                        elif not getattr(args, "quiet", False):
                            suffix = f" ({status})" if status else ""
                            print(f"[batuta] {node_name}{suffix}", file=sys.stderr, flush=True)

                snapshot = await graph.aget_state(config)
                if snapshot.next:
                    interrupts = []
                    for task_info in getattr(snapshot, "tasks", []) or []:
                        for intr in getattr(task_info, "interrupts", []) or []:
                            interrupts.append(getattr(intr, "value", intr))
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
                return 0
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def _cmd_token(args: argparse.Namespace) -> int:
    if args.token_command == "issue":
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
        audit_log = create_audit_log(
            args.audit_db, postgres_dsn=getattr(args, "postgres_dsn", None)
        )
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
        print(json.dumps(inspect_sandbox_config(args.sandbox_config), indent=2))
        return 0
    return 1


def _cmd_gc(args: argparse.Namespace) -> int:
    from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver

    dsn = args.postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    active_threads: set[str] = set()
    if dsn or Path(args.backlog_db).exists():
        backlog_store = create_backlog_store(args.backlog_db, postgres_dsn=dsn)
        active_threads = {t.thread_id for t in backlog_store.list_active_for_dedup()}

    pruned_threads: list[str] = []
    if not dsn and Path(args.checkpoints_db).exists():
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

    report = {
        "event": "gc_complete",
        "dry_run": bool(args.dry_run),
        "older_than_days": int(args.older_than_days),
        "pruned_checkpoint_threads": pruned_threads,
        "pruned_telemetry_spans": pruned_spans,
        "pruned_revoked_tokens": pruned_tokens,
    }
    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        prefix = "[DRY RUN] Would prune" if args.dry_run else "Pruned"
        print(
            f"{prefix} (> {args.older_than_days}d): "
            f"{len(pruned_threads)} checkpoint thread(s), "
            f"{pruned_spans} telemetry span(s), "
            f"{pruned_tokens} revoked token(s)."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="batuta", description="Batuta Autonomous Engineering CLI")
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

    run_p = sub.add_parser("run", help="Execute a JSON task")
    run_p.add_argument("--task-file", required=True, help="Path to TaskInput JSON file")
    run_p.add_argument(
        "--fast-path",
        action="store_true",
        help="Skip multi-agent deliberation and peer review for lightweight runs",
    )
    run_p.add_argument("--models-config", default="config/models.yaml")
    run_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    run_p.add_argument("--governance-config", default="config/governance.yaml")
    run_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    run_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    run_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    run_p.add_argument(
        "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
    )
    run_p.add_argument("--postgres-dsn", default=None)
    run_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    run_p.add_argument("--dry-run", action="store_true")

    res_p = sub.add_parser("resume", help="Resume an interrupted HITL thread")
    res_p.add_argument("--thread-id", required=True)
    res_p.add_argument("--decision", choices=["APPROVE", "REVISE", "ABORT"], required=True)
    res_p.add_argument("--reviewer", required=True)
    res_p.add_argument("--instructions", default=None)
    res_p.add_argument("--models-config", default="config/models.yaml")
    res_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    res_p.add_argument("--governance-config", default="config/governance.yaml")
    res_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    res_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    res_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    res_p.add_argument(
        "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
    )
    res_p.add_argument("--postgres-dsn", default=None)
    res_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    res_p.add_argument("--dry-run", action="store_true")

    scan_p = sub.add_parser("scan", help="Scan repository for autonomous Track B bugs")
    scan_p.add_argument("--repo", default=".")
    scan_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    scan_p.add_argument("--models-config", default="config/models.yaml")
    scan_p.add_argument("--governance-config", default="config/governance.yaml")
    scan_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    scan_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    scan_p.add_argument("--postgres-dsn", default=None)
    scan_p.add_argument("--enable-cli-scanners", action="store_true")
    scan_p.add_argument(
        "--since", default=None, help="Incremental scan of files changed since git ref"
    )
    scan_p.add_argument("--max-files", type=int, default=200)
    scan_p.add_argument("--publish-github-issues", action="store_true")
    scan_p.add_argument("--dry-run", action="store_true")

    inj_p = sub.add_parser("inject-feature", help="Inject a priority Track A feature request")
    inj_p.add_argument("--ticket-id", default=None)
    inj_p.add_argument("--title", required=True)
    inj_p.add_argument("--description", required=True)
    inj_p.add_argument("--target-files", nargs="+", required=True)
    inj_p.add_argument("--repo", default=".")
    inj_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    inj_p.add_argument("--models-config", default="config/models.yaml")
    inj_p.add_argument("--governance-config", default="config/governance.yaml")
    inj_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    inj_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    inj_p.add_argument("--postgres-dsn", default=None)
    inj_p.add_argument("--dry-run", action="store_true")

    wrk_p = sub.add_parser("worker-once", help="Claim and execute the highest-priority queued item")
    wrk_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    wrk_p.add_argument("--models-config", default="config/models.yaml")
    wrk_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    wrk_p.add_argument("--governance-config", default="config/governance.yaml")
    wrk_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    wrk_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    wrk_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    wrk_p.add_argument(
        "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
    )
    wrk_p.add_argument("--postgres-dsn", default=None)
    wrk_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    wrk_p.add_argument("--dry-run", action="store_true")

    wrkd_p = sub.add_parser("worker", help="Run continuous autonomous worker loop")
    wrkd_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    wrkd_p.add_argument("--models-config", default="config/models.yaml")
    wrkd_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    wrkd_p.add_argument("--governance-config", default="config/governance.yaml")
    wrkd_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    wrkd_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    wrkd_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    wrkd_p.add_argument(
        "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
    )
    wrkd_p.add_argument("--postgres-dsn", default=None)
    wrkd_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    wrkd_p.add_argument("--poll-interval", type=float, default=2.0)
    wrkd_p.add_argument("--max-cycles", type=int, default=None)
    wrkd_p.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Concurrent ticket workers (default: min(N/2, 4) based on CPU count)",
    )
    wrkd_p.add_argument("--dry-run", action="store_true")

    pm_p = sub.add_parser("post-merge", help="Synchronize knowledge store after PR merge")
    pm_p.add_argument("--ticket-id", required=True)
    pm_p.add_argument("--repo", default=".")
    pm_p.add_argument("--merge-sha", default="HEAD")
    pm_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    pm_p.add_argument("--models-config", default="config/models.yaml")
    pm_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    pm_p.add_argument("--postgres-dsn", default=None)
    pm_p.add_argument("--dry-run", action="store_true")

    tel_p = sub.add_parser("telemetry", help="Print telemetry dashboard metrics")
    tel_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    tel_p.add_argument("--postgres-dsn", default=None)
    tel_p.add_argument("--export-jsonl", default=None)

    bench_p = sub.add_parser("benchmark", help="Run N-tier routing benchmark optimization suite")
    bench_p.add_argument("--benchmarks-config", default="config/benchmarks.yaml")
    bench_p.add_argument("--models-config", default="config/models.yaml")
    bench_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    bench_p.add_argument("--governance-config", default="config/governance.yaml")
    bench_p.add_argument("--live", action="store_true")
    bench_p.add_argument("--dry-run", action="store_true")
    bench_p.add_argument("--write-overrides", default=None)

    mcp_p = sub.add_parser("mcp-stdio", help="Run MCP Control Server over stdin/stdout")
    mcp_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    mcp_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    mcp_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    mcp_p.add_argument("--models-config", default="config/models.yaml")
    mcp_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    mcp_p.add_argument("--governance-config", default="config/governance.yaml")
    mcp_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    mcp_p.add_argument("--postgres-dsn", default=None)
    mcp_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    mcp_p.add_argument("--dry-run", action="store_true")

    srv_p = sub.add_parser("serve", help="Run HTTP/SSE MCP Server & Mobile PWA Dashboard")
    srv_p.add_argument("--host", default="127.0.0.1")
    srv_p.add_argument("--port", type=int, default=8765)
    srv_p.add_argument("--auth-token", default=None)
    srv_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    srv_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    srv_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    srv_p.add_argument("--models-config", default="config/models.yaml")
    srv_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    srv_p.add_argument("--governance-config", default="config/governance.yaml")
    srv_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    srv_p.add_argument("--postgres-dsn", default=None)
    srv_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    srv_p.add_argument("--with-worker", action="store_true")
    srv_p.add_argument("--poll-interval", type=float, default=2.0)
    srv_p.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Concurrent ticket workers when --with-worker is enabled (default: min(N/2, 4))",
    )
    srv_p.add_argument("--dry-run", action="store_true")

    init_p = sub.add_parser("init", help="Initialize .batuta/ config and knowledge store in a repo")
    init_p.add_argument("--repo", default=".")
    init_p.add_argument("--force", action="store_true")
    init_p.add_argument("--format", choices=["text", "json"], default="text")

    doc_p = sub.add_parser("doctor", help="Run pre-flight environment diagnostics")
    doc_p.add_argument("--repo", default=".")
    doc_p.add_argument("--models-config", default="config/models.yaml")
    doc_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    doc_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    doc_p.add_argument("--postgres-dsn", default=None)
    doc_p.add_argument("--format", choices=["text", "json"], default="text")

    st_p = sub.add_parser("status", help="Show pending HITL interrupts, backlog, budget & memory")
    st_p.add_argument("--repo", default=".")
    st_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    st_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    st_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    st_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    st_p.add_argument("--governance-config", default="config/governance.yaml")
    st_p.add_argument("--postgres-dsn", default=None)
    st_p.add_argument("--format", choices=["text", "json"], default="text")

    fix_p = sub.add_parser("fix", help="Run an ad-hoc governed fix without writing a task JSON")
    fix_p.add_argument("prompt", help="Natural-language description of the fix or change")
    fix_p.add_argument("--repo", default=".")
    fix_p.add_argument("--files", nargs="+", default=None)
    fix_p.add_argument("--title", default=None)
    fix_p.add_argument("--ticket-id", default=None)
    fix_p.add_argument("--base-branch", default="main")
    fix_p.add_argument(
        "--fast-path",
        action="store_true",
        help="Skip multi-agent deliberation and peer review for lightweight runs",
    )
    fix_p.add_argument("--models-config", default="config/models.yaml")
    fix_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    fix_p.add_argument("--governance-config", default="config/governance.yaml")
    fix_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    fix_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    fix_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    fix_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    fix_p.add_argument(
        "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
    )
    fix_p.add_argument("--postgres-dsn", default=None)
    fix_p.add_argument("--dry-run", action="store_true")
    fix_p.add_argument("--format", choices=["text", "json"], default="text")
    fix_p.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)
    fix_p.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS)

    tok_p = sub.add_parser("token", help="Manage signed reviewer bearer tokens")
    tok_sub = tok_p.add_subparsers(dest="token_command", required=True)
    tok_issue = tok_sub.add_parser("issue", help="Issue an HMAC-SHA256 signed reviewer token")
    tok_issue.add_argument("--reviewer", required=True)
    tok_issue.add_argument("--role", choices=["admin", "reviewer", "operator"], default="reviewer")
    tok_issue.add_argument("--ttl-hours", type=float, default=24.0)
    tok_issue.add_argument("--auth-token", default=None)
    tok_issue.add_argument("--format", choices=["text", "json"], default="text")

    tok_rev = tok_sub.add_parser("revoke", help="Revoke an issued reviewer token by jti")
    tok_rev.add_argument("--jti", required=True)
    tok_rev.add_argument("--reviewer", default="admin")
    tok_rev.add_argument("--reason", default="")
    tok_rev.add_argument("--audit-db", default=".batuta/governance_audit.db")
    tok_rev.add_argument("--postgres-dsn", default=None)

    sb_p = sub.add_parser("sandbox", help="Build and inspect sandbox container profiles")
    sb_sub = sb_p.add_subparsers(dest="sandbox_command", required=True)
    sb_build = sb_sub.add_parser("build", help="Build a hardened Batuta sandbox container image")
    sb_build.add_argument(
        "--profile",
        choices=["python", "node", "rust", "go", "polyglot"],
        default="python",
    )
    sb_build.add_argument("--tag", default=None)
    sb_build.add_argument("--docker-dir", default="docker")
    sb_build.add_argument("--dry-run", action="store_true")

    sb_insp = sb_sub.add_parser("inspect", help="Inspect active sandbox configuration & image")
    sb_insp.add_argument("--sandbox-config", default="config/sandbox.yaml")

    gc_p = sub.add_parser(
        "gc", help="Prune completed checkpoints, old telemetry spans, and expired revoked tokens"
    )
    gc_p.add_argument("--older-than-days", type=int, default=30)
    gc_p.add_argument("--checkpoints-db", default=".batuta/checkpoints.db")
    gc_p.add_argument("--backlog-db", default=".batuta/backlog.db")
    gc_p.add_argument("--telemetry-db", default=".batuta/telemetry.db")
    gc_p.add_argument("--audit-db", default=".batuta/governance_audit.db")
    gc_p.add_argument("--postgres-dsn", default=None)
    gc_p.add_argument("--dry-run", action="store_true")
    gc_p.add_argument("--format", choices=["text", "json"], default="json")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(
        verbose=bool(getattr(args, "verbose", False)),
        quiet=bool(getattr(args, "quiet", False)),
    )
    if args.command == "run":
        return asyncio.run(_run_task(args))
    if args.command == "resume":
        return asyncio.run(_resume_task(args))
    if args.command == "scan":
        return _cmd_scan(args)
    if args.command == "inject-feature":
        return _cmd_inject_feature(args)
    if args.command == "worker-once":
        return asyncio.run(_cmd_worker_once(args))
    if args.command == "worker":
        return asyncio.run(_cmd_worker(args))
    if args.command == "post-merge":
        return _cmd_post_merge(args)
    if args.command == "telemetry":
        return _cmd_telemetry(args)
    if args.command == "benchmark":
        return _cmd_benchmark(args)
    if args.command == "mcp-stdio":
        return asyncio.run(_cmd_mcp_stdio(args))
    if args.command == "serve":
        return asyncio.run(_cmd_serve(args))
    if args.command == "init":
        return _cmd_init(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "fix":
        return asyncio.run(_cmd_fix(args))
    if args.command == "token":
        return _cmd_token(args)
    if args.command == "sandbox":
        return _cmd_sandbox(args)
    if args.command == "gc":
        return _cmd_gc(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
