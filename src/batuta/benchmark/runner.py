from pathlib import Path

import yaml

from batuta.benchmark.schemas import (
    BenchmarkCase,
    ProfileEvaluationResult,
    RoutingOptimizationReport,
    RoutingProfileConfig,
)
from batuta.gateway.model_registry import ModelRegistry, estimate_call_cost_usd


class BenchmarkSuiteRunner:
    """Evaluates N-tier routing profiles across historical benchmark cases."""

    def __init__(self, model_registry: ModelRegistry) -> None:
        self.model_registry = model_registry

    @staticmethod
    def load_suite(
        benchmarks_path: str | Path = "config/benchmarks.yaml",
    ) -> tuple[list[BenchmarkCase], list[RoutingProfileConfig]]:
        raw = yaml.safe_load(Path(benchmarks_path).read_text(encoding="utf-8")) or {}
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
