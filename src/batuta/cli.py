import argparse
import asyncio
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from langgraph.types import Command

from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.gateway.model_registry import ModelRegistry
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.graph.state import BatutaPhase1State, HumanApprovalDecision, Phase1TaskInput
from batuta.graph.workflow import (
    WorkflowDependencies,
    build_phase1_graph,
    build_phase2_graph,
    create_checkpointer,
)
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import DriverKind, SandboxManager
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
) -> WorkflowDependencies:
    return WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(knowledge_dir),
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
    )


async def _run_task(args: argparse.Namespace) -> int:
    raw_task = json.loads(Path(args.task_file).read_text(encoding="utf-8"))
    task = Phase1TaskInput(**raw_task)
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
            )
            async with create_checkpointer(args.postgres_dsn) as checkpointer:
                graph = (
                    build_phase2_graph(deps, checkpointer=checkpointer)
                    if args.phase == 2
                    else build_phase1_graph(deps, checkpointer=checkpointer)
                )
                initial_state: BatutaPhase1State = {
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
                if args.phase == 2:
                    summary["deliberation_turns"] = (values.get("deliberation_result") or {}).get(
                        "turns_used"
                    )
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
            )
            async with create_checkpointer(args.postgres_dsn) as checkpointer:
                graph = (
                    build_phase2_graph(deps, checkpointer=checkpointer)
                    if args.phase == 2
                    else build_phase1_graph(deps, checkpointer=checkpointer)
                )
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="batuta", description="Batuta Autonomous Engineering CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Execute a JSON task")
    run_p.add_argument("--task-file", required=True, help="Path to Phase1TaskInput JSON file")
    run_p.add_argument("--phase", choices=[1, 2], type=int, default=2)
    run_p.add_argument("--models-config", default="config/models.yaml")
    run_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    run_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    run_p.add_argument(
        "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
    )
    run_p.add_argument("--postgres-dsn", default=None)
    run_p.add_argument("--dry-run", action="store_true")

    res_p = sub.add_parser("resume", help="Resume an interrupted HITL thread")
    res_p.add_argument("--thread-id", required=True)
    res_p.add_argument("--decision", choices=["APPROVE", "REVISE", "ABORT"], required=True)
    res_p.add_argument("--reviewer", required=True)
    res_p.add_argument("--instructions", default=None)
    res_p.add_argument("--phase", choices=[1, 2], type=int, default=2)
    res_p.add_argument("--models-config", default="config/models.yaml")
    res_p.add_argument("--sandbox-config", default="config/sandbox.yaml")
    res_p.add_argument("--knowledge-dir", default=".batuta/knowledge")
    res_p.add_argument(
        "--driver", choices=["docker", "arapuca_vm", "arapuca_process"], default=None
    )
    res_p.add_argument("--postgres-dsn", default=None)
    res_p.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        return asyncio.run(_run_task(args))
    if args.command == "resume":
        return asyncio.run(_resume_task(args))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
