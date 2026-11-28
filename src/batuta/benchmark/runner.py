import asyncio
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from batuta.benchmark.schemas import (
    BenchmarkCase,
    ProfileEvaluationResult,
    RoutingOptimizationReport,
    RoutingProfileConfig,
)
from batuta.defaults import resolve_config_path
from batuta.gateway.model_registry import ModelRegistry, estimate_call_cost_usd


class BenchmarkSuiteRunner:
    """Evaluates N-tier routing profiles across historical benchmark cases."""

    def __init__(self, model_registry: ModelRegistry) -> None:
        self.model_registry = model_registry

    @staticmethod
    def load_suite(
        benchmarks_path: str | Path = "config/benchmarks.yaml",
    ) -> tuple[list[BenchmarkCase], list[RoutingProfileConfig]]:
        resolved = resolve_config_path(benchmarks_path, "benchmarks.yaml")
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
        cases = [BenchmarkCase(**c) for c in (raw.get("cases") or [])]
        profiles = [RoutingProfileConfig(**p) for p in (raw.get("profiles") or [])]
        return cases, profiles

    def evaluate_profile(
        self,
        profile: RoutingProfileConfig,
        cases: list[BenchmarkCase],
    ) -> ProfileEvaluationResult:
        resolved = 0
        total_attempts = 0
        escalations = 0
        total_tokens = 0
        total_cost = 0.0

        for case in cases:
            rank = max(1, min(profile.initial_implementer_rank, self.model_registry.max_rank))
            for attempt in range(1, profile.max_attempts + 1):
                total_attempts += 1
                ep = self.model_registry.get_candidates(rank)[0]
                prompt_toks = int(case.simulated_tokens_per_attempt * 0.7)
                comp_toks = case.simulated_tokens_per_attempt - prompt_toks
                total_tokens += case.simulated_tokens_per_attempt
                total_cost += estimate_call_cost_usd(ep, rank, prompt_toks, comp_toks)

                if rank >= case.min_capable_rank:
                    resolved += 1
                    break

                if attempt < profile.max_attempts:
                    should_step = profile.step_up_on_first_failure or attempt >= 2
                    if should_step and rank < self.model_registry.max_rank:
                        rank += 1
                        escalations += 1

        cases_total = len(cases)
        res_rate = (resolved / cases_total) if cases_total else 0.0
        avg_attempts = (total_attempts / cases_total) if cases_total else 0.0
        cost_per_resolved = (total_cost / resolved) if resolved else float("inf")

        return ProfileEvaluationResult(
            profile_name=profile.profile_name,
            cases_total=cases_total,
            cases_resolved=resolved,
            resolution_rate=round(res_rate, 4),
            average_attempts=round(avg_attempts, 2),
            step_up_escalations=escalations,
            total_tokens=total_tokens,
            total_estimated_cost_usd=round(total_cost, 6),
            cost_per_resolved_case_usd=round(cost_per_resolved, 6) if resolved else 999999.0,
        )

    def run(
        self, benchmarks_path: str | Path = "config/benchmarks.yaml"
    ) -> RoutingOptimizationReport:
        cases, profiles = self.load_suite(benchmarks_path)
        results = [self.evaluate_profile(p, cases) for p in profiles]
        if not results:
            raise ValueError("No routing profiles configured in benchmarks file.")

        best = max(
            results,
            key=lambda r: (r.resolution_rate, -r.cost_per_resolved_case_usd, -r.total_tokens),
        )
        best_profile = next(p for p in profiles if p.profile_name == best.profile_name)

        recommended_overrides = {
            "implementer_coder": {
                "min_rank": best_profile.initial_implementer_rank,
                "max_rank": self.model_registry.max_rank,
            },
            "security_auditor": {
                "min_rank": min(3, self.model_registry.max_rank),
                "max_rank": self.model_registry.max_rank,
            },
            "triage_router": {"min_rank": 1, "max_rank": self.model_registry.max_rank},
        }
        rationale = (
            f"Profile '{best.profile_name}' achieved {best.resolution_rate * 100:.1f}% resolution "
            f"({best.cases_resolved}/{best.cases_total}) at "
            f"${best.cost_per_resolved_case_usd:.5f}/resolved case with "
            f"{best.step_up_escalations} step-up escalation(s)."
        )
        return RoutingOptimizationReport(
            evaluated_profiles=results,
            recommended_profile=best.profile_name,
            recommended_agent_overrides=recommended_overrides,
            rationale=rationale,
        )

    def _build_report_from_results(
        self,
        profiles: list[RoutingProfileConfig],
        results: list[ProfileEvaluationResult],
        *,
        mode_label: str = "live replay",
    ) -> RoutingOptimizationReport:
        if not results:
            raise ValueError("No routing profiles configured in benchmarks file.")
        best = max(
            results,
            key=lambda r: (r.resolution_rate, -r.cost_per_resolved_case_usd, -r.total_tokens),
        )
        best_profile = next(p for p in profiles if p.profile_name == best.profile_name)
        recommended_overrides = {
            "implementer_coder": {
                "min_rank": best_profile.initial_implementer_rank,
                "max_rank": self.model_registry.max_rank,
            },
            "security_auditor": {
                "min_rank": min(3, self.model_registry.max_rank),
                "max_rank": self.model_registry.max_rank,
            },
            "triage_router": {"min_rank": 1, "max_rank": self.model_registry.max_rank},
        }
        rationale = (
            f"Profile '{best.profile_name}' ({mode_label}) achieved "
            f"{best.resolution_rate * 100:.1f}% resolution "
            f"({best.cases_resolved}/{best.cases_total}) at "
            f"${best.cost_per_resolved_case_usd:.5f}/resolved case with "
            f"{best.step_up_escalations} step-up escalation(s)."
        )
        return RoutingOptimizationReport(
            evaluated_profiles=results,
            recommended_profile=best.profile_name,
            recommended_agent_overrides=recommended_overrides,
            rationale=rationale,
        )

    async def _aexecute_case_live(
        self,
        case: BenchmarkCase,
        profile: RoutingProfileConfig,
        *,
        sandbox_config: str,
        governance_config: str,
        dry_run_sandbox: bool,
    ) -> tuple[bool, int, int, int, float]:
        from langgraph.checkpoint.memory import MemorySaver

        from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
        from batuta.deliberation.peer_review import PostImplementationPeerReviewer
        from batuta.gateway.proxy import ModelGatewayProxy
        from batuta.governance.audit_log import GovernanceAuditLog
        from batuta.governance.circuit_breaker import TicketCircuitBreaker
        from batuta.governance.config import load_governance_config
        from batuta.governance.policies import GovernancePolicyEngine
        from batuta.graph.state import BatutaWorkflowState
        from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
        from batuta.knowledge.store import KnowledgeStore
        from batuta.sandbox.manager import SandboxManager
        from batuta.telemetry.store import TelemetryStore
        from batuta.vcs.pr_publisher import DraftPRPublisher
        from batuta.verification.gate_runner import VerificationGateRunner
        from batuta.workers.coding_harness import HeadlessCodingHarness

        prev_tel = self.model_registry._telemetry_store
        prev_brk = self.model_registry._circuit_breaker
        try:
            with tempfile.TemporaryDirectory(prefix=f"batuta-bench-{case.case_id}-") as tmpdir:
                tmp = Path(tmpdir)
                gov_cfg = load_governance_config(governance_config)
                tel_store = TelemetryStore(tmp / "telemetry.db")
                socket_dir = tmp / "proxy"
                async with ModelGatewayProxy(
                    self.model_registry, socket_dir=socket_dir, tcp_port=0
                ) as proxy:
                    deps = WorkflowDependencies(
                        model_registry=self.model_registry,
                        knowledge_store=KnowledgeStore(tmp / "knowledge"),
                        sandbox_manager=SandboxManager(sandbox_config, dry_run=dry_run_sandbox),
                        coding_harness=HeadlessCodingHarness(),
                        gate_runner=VerificationGateRunner(
                            max_configured_rank=self.model_registry.max_rank,
                            max_attempts=profile.max_attempts,
                        ),
                        pr_publisher=DraftPRPublisher(),
                        proxy=proxy,
                        persist_knowledge=False,
                        dry_run_vcs=True,
                        deliberation_orchestrator=BatutaGroupChatOrchestrator(
                            self.model_registry, dry_run=dry_run_sandbox
                        ),
                        peer_reviewer=PostImplementationPeerReviewer(
                            self.model_registry, dry_run=dry_run_sandbox
                        ),
                        telemetry_store=tel_store,
                        circuit_breaker=TicketCircuitBreaker(gov_cfg.circuit_breakers, tel_store),
                        governance_policy=GovernancePolicyEngine(gov_cfg.hitl_policies),
                        audit_log=GovernanceAuditLog(tmp / "audit.db"),
                    )
                    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
                    ticket_id = f"{case.case_id}-{profile.profile_name}"
                    thread_id = f"batuta-{ticket_id}"
                    init_state: BatutaWorkflowState = {
                        "task": {
                            "ticket_id": ticket_id,
                            "repo_url": case.repo_url,
                            "base_branch": case.base_branch,
                            "title": case.title,
                            "description": case.description,
                            "target_files": list(case.target_files),
                            "test_commands": list(case.test_commands),
                            "initial_rank": profile.initial_implementer_rank,
                            "max_attempts": profile.max_attempts,
                        },
                        "thread_id": thread_id,
                        "sandbox_id": None,
                        "branch_name": f"batuta/{ticket_id}",
                        "current_rank": profile.initial_implementer_rank,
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
                    out: dict[str, Any] = await graph.ainvoke(
                        init_state, config={"configurable": {"thread_id": thread_id}}
                    )
                    passed = bool(out.get("pr_url")) and "__interrupt__" not in out
                    attempts_used = int(out.get("attempt_number") or 1)
                    escalations = 1 if out.get("escalated_from_rank") is not None else 0
                    usage = tel_store.get_ticket_usage(ticket_id)
                    return (
                        passed,
                        attempts_used,
                        escalations,
                        usage.total_tokens,
                        usage.total_cost_usd,
                    )
        finally:
            self.model_registry.attach_telemetry(prev_tel, prev_brk)

    def _execute_case_live(
        self,
        case: BenchmarkCase,
        profile: RoutingProfileConfig,
        *,
        sandbox_config: str,
        governance_config: str,
        dry_run_sandbox: bool,
    ) -> tuple[bool, int, int, int, float]:
        return asyncio.run(
            self._aexecute_case_live(
                case,
                profile,
                sandbox_config=sandbox_config,
                governance_config=governance_config,
                dry_run_sandbox=dry_run_sandbox,
            )
        )

    def run_live_replay(
        self,
        benchmarks_path: str | Path = "config/benchmarks.yaml",
        *,
        sandbox_config: str = "config/sandbox.yaml",
        governance_config: str = "config/governance.yaml",
        dry_run_sandbox: bool = False,
        write_overrides_path: str | Path | None = None,
        case_executor: Callable[
            [BenchmarkCase, RoutingProfileConfig], tuple[bool, int, int, int, float]
        ]
        | None = None,
    ) -> RoutingOptimizationReport:
        """Executes benchmark cases through the governed workflow (or injected executor) to collect empirical metrics."""
        cases, profiles = self.load_suite(benchmarks_path)
        results: list[ProfileEvaluationResult] = []

        for profile in profiles:
            resolved = 0
            total_attempts = 0
            escalations = 0
            total_tokens = 0
            total_cost = 0.0

            for case in cases:
                if case_executor is not None:
                    passed, attempts, esc_count, toks, cost = case_executor(case, profile)
                else:
                    passed, attempts, esc_count, toks, cost = self._execute_case_live(
                        case,
                        profile,
                        sandbox_config=sandbox_config,
                        governance_config=governance_config,
                        dry_run_sandbox=dry_run_sandbox,
                    )
                if passed:
                    resolved += 1
                total_attempts += attempts
                escalations += esc_count
                total_tokens += toks
                total_cost += cost

            cases_total = len(cases)
            res_rate = (resolved / cases_total) if cases_total else 0.0
            avg_attempts = (total_attempts / cases_total) if cases_total else 0.0
            cost_per_resolved = (total_cost / resolved) if resolved else 999999.0
            results.append(
                ProfileEvaluationResult(
                    profile_name=profile.profile_name,
                    cases_total=cases_total,
                    cases_resolved=resolved,
                    resolution_rate=round(res_rate, 4),
                    average_attempts=round(avg_attempts, 2),
                    step_up_escalations=escalations,
                    total_tokens=total_tokens,
                    total_estimated_cost_usd=round(total_cost, 6),
                    cost_per_resolved_case_usd=round(cost_per_resolved, 6),
                )
            )

        report = self._build_report_from_results(profiles, results, mode_label="live replay")
        if write_overrides_path is not None:
            out_path = Path(write_overrides_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                yaml.safe_dump(
                    {"agent_overrides": report.recommended_agent_overrides},
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
        return report
